/**
 * 手臂 / 骨链验收（M6 追加）。
 *
 * 起因：用户实测「不做动作时看不到手臂、做动作时手势是畸形的」。
 * 根因是播放端的骨架对齐在骨链上被重复施加（见 motionPlayer.js 的 _chainAlign）。
 *
 * 这个脚本把「改对了」变成四条可复现的数字判据：
 *
 *   1. 静止姿势 —— 模型每根手臂 / 手指骨骼的世界方向必须等于演员的静止方向（片段里的 rest_dirs）。
 *      修之前前臂指 -x（横穿身体）、手被拧到身体中轴 x≈-0.09（应该 ≈+0.11），这条会大红。
 *      注意：手臂这一串还要再乘一次**手语准备位** E（`SIGNING_BASE`，双臂略前摆 + 外展）——
 *      那是"基准姿势"，不是动作数据的一部分；E 由页面通过 `window.__voxsign.armBase()` 给出，
 *      验收要按 `E · rest_dir` 比，否则会把准备位当成偏差。
 *   2. 手的落点 —— 静止时手垂在身侧（|x| ∈ [0.03, 0.35]、y ∈ [0.6, 1.05]），且不越过身体中线。
 *   3. 动作中的骨骼方向 —— 对每个片段、每个采样帧，按 retarget.py 的定义从片段数据重建成
 *      「演员当前方向」（F_b = F_parent · D_local，方向 = F_b · rest_dir），
 *      再和数字人在**同一时刻**的真实世界方向逐根比对，最大偏差必须 < 3 度。
 *      这条是硬证据：手举到哪，数据里就指到哪，中间没有被多叠一次对齐。
 *   4. 手在画面里 —— 用**加载时那一次取景**（应用播放中不再重算相机，所以那就是用户看到的取景）
 *      把手臂 / 手 / 指尖投到画面坐标，|ndc| 必须 ≤ 0.98。姿势算对了但手在画外，
 *      用户看到的仍然是「看不到手臂」。
 *   5. 手真的露在外面 —— 从相机往手部骨骼打一条射线，最近命中点不能比骨骼本身近一截。
 *      方向对了、也在画面里，手照样可能整只被衣服盖住（这个模型的外套又宽又长）——
 *      那正是用户那句「看不见手」。
 *
 * 采样一律走 window.__voxsign.poseAt（把动作停在指定时刻），不靠 sleep（M1 立的规矩）。
 *
 *   node verify-arms.mjs                     # 全库
 *   node verify-arms.mjs --words 我,谢谢     # 只查几个词，迭代时用
 */
import { chromium } from 'playwright';
import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';

const ARGS = process.argv.slice(2);
const pick = (name, fallback) => {
  const index = ARGS.indexOf(name);
  return index >= 0 ? ARGS[index + 1] : fallback;
};
const VITE_PORT = Number(pick('--vite-port', '5198'));
const WS_PORT = Number(pick('--ws-port', '8030'));
const PYTHON = process.env.VOXSIGN_PYTHON || 'python';
const HERE = new URL('.', import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, '$1');
const PIPELINE = `${HERE}../pipeline`;
const BASE = `http://localhost:${VITE_PORT}/`;
const WS_URL = `ws://127.0.0.1:${WS_PORT}/ws/session`;
const ONLY = (pick('--words', '') || '').split(/[,，\s]+/).filter(Boolean);
const MAX_DIR_DEG = Number(pick('--max-dir-deg', '3'));
const MAX_NDC = Number(pick('--max-ndc', '0.98'));   // 画面坐标 ±1 是边界，留 2% 余量
const SAMPLE_FRACTIONS = [0.15, 0.5, 0.85];          // 动作主体窗口内的相对位置

const problems = [];
const errors = [];
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function waitForUrl(url, timeoutMs) {
  const started = Date.now();
  while (Date.now() - started < timeoutMs) {
    try {
      if ((await fetch(url)).ok) return true;
    } catch { /* 还没起来 */ }
    await wait(400);
  }
  return false;
}

function stop(child) {
  if (!child?.pid) return;
  try {
    if (process.platform === 'win32') {
      spawnSync('taskkill', ['/pid', String(child.pid), '/T', '/F'], { stdio: 'ignore' });
    } else {
      child.kill('SIGTERM');
    }
  } catch { /* 已经没了 */ }
}

async function ensure(cmd, args, cwd, probe) {
  if (await waitForUrl(probe, 1500)) return null;   // 已经有一个在跑就直接用
  const child = spawn(cmd, args, { cwd, shell: true, stdio: 'ignore' });
  if (!(await waitForUrl(probe, 90000))) {
    stop(child);
    throw new Error(`${cmd} ${args.join(' ')} 起不来（probe ${probe}）`);
  }
  return child;
}

const vite = await ensure('npm', ['run', 'dev', '--', '--port', String(VITE_PORT), '--strictPort'], HERE, BASE);
const backend = await ensure(PYTHON, ['server.py', '--asr', 'replay', '--port', String(WS_PORT)], PIPELINE, `http://127.0.0.1:${WS_PORT}/health`);
fs.mkdirSync('docs', { recursive: true });

const browser = await chromium.launch({ args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader'] });
const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
page.on('pageerror', (err) => errors.push(`pageerror: ${err.message}`));
page.on('console', (message) => {
  if (message.type() === 'error') errors.push(message.text());
});
await page.goto(`${BASE}?ws=${encodeURIComponent(WS_URL)}`, { waitUntil: 'load' });
await page.waitForFunction(() => window.__voxsign?.state?.().ready === true, undefined, { timeout: 90000 });

// 页面里反复要用的两件小事：读骨骼世界位置、把世界位置投成画面坐标。
// 注入成全局函数，后面几个采样段落共用同一套算式（少写一遍就少一处不一致）。
await page.addScriptTag({
  content: `
    window.__arms = (() => {
      const player = () => window.__voxsign.player;
      const Vec3 = () => player().bones.get('hips').restPos.constructor;
      const posOf = (name) => {
        const elements = player().bones.get(name).node.matrixWorld.elements;
        const Vec3ctor = Vec3();
        return new Vec3ctor(elements[12], elements[13], elements[14]);
      };
      const cameraBasis = (view) => {
        const Vec3ctor = Vec3();
        const at = new Vec3ctor().fromArray(view.position);
        const forward = new Vec3ctor().fromArray(view.target).sub(at).normalize();
        const right = forward.clone().cross(new Vec3ctor(0, 1, 0)).normalize();
        const up = right.clone().cross(forward).normalize();
        const halfAngle = (view.fov * Math.PI) / 180 / 2;
        return { at, forward, right, up, halfAngle };
      };
      const ndcOf = (name, basis, view) => {
        const node = player().bones.get(name)?.node;
        if (!node) return null;
        const Vec3ctor = Vec3();
        const offset = node.getWorldPosition(new Vec3ctor()).sub(basis.at);
        const depth = offset.dot(basis.forward);
        if (!(depth > 0.01)) return null;   // 跑到相机后面了，谈不上"在画面里"
        return [
          Number((offset.dot(basis.right) / depth / (Math.tan(basis.halfAngle) * view.aspect)).toFixed(3)),
          Number((offset.dot(basis.up) / depth / Math.tan(basis.halfAngle)).toFixed(3)),
        ];
      };
      return {
        posOf,
        round: (value) => Number(value.toFixed(3)),
        dirErrorDeg: (name, child, restDir, base) => {
          const Vec3ctor = Vec3();
          const actual = posOf(child).sub(posOf(name)).normalize();
          const rest = new Vec3ctor().fromArray(restDir).normalize();
          // 手语准备位（SIGNING_BASE）：期望方向是"演员静止方向再乘上 E"（整条手臂一起转的）
          if (base) rest.applyQuaternion(new (player().bones.get('hips').node.quaternion.constructor)().fromArray(base));
          return Math.acos(Math.min(1, Math.max(-1, actual.dot(rest)))) * (180 / Math.PI);
        },
        frame: (view, names) => {
          player().vrm.scene.updateWorldMatrix(true, true);
          const basis = cameraBasis(view);
          return names.map((name) => ({ bone: name, ndc: ndcOf(name, basis, view) }));
        },
      };
    })();
  `,
});

const HAND_BONES = [
  'leftLowerArm', 'rightLowerArm', 'leftHand', 'rightHand',
  'leftIndexDistal', 'rightIndexDistal', 'leftThumbDistal', 'rightThumbDistal',
  'leftLittleDistal', 'rightLittleDistal',
];

try {
  // 加载时那一次取景就是应用播放中用的取景（播放中不重算相机），先把它记下来。
  // 注意不能在这里再调一次 framing('upper')：那会用"当前这一帧"重算，把要验的东西改掉。
  const view = await page.evaluate(() => window.__voxsign.view());
  const idleFrame = await page.evaluate((names) => window.__arms.frame(window.__voxsign.view(), names), HAND_BONES);
  await wait(250);
  await page.screenshot({ path: 'docs/m6-arms-idle.png' });

  // ---------------------------------------------------------------- 1 + 2 静止姿势
  const idle = await page.evaluate(() => {
    const arms = window.__arms;
    const player = window.__voxsign.player;
    const restDirs = player._restDirs ?? {};
    const base = window.__voxsign.armBase();
    const rows = [];
    for (const name of Object.keys(restDirs)) {
      const child = player.children.get(name);
      if (!child || !player.bones.has(child)) continue;   // 末端骨骼没有子节点，位置差量不出方向
      const nowDir = arms.posOf(child).sub(arms.posOf(name)).normalize();
      rows.push({
        bone: name,
        error_deg: Number(arms.dirErrorDeg(name, child, restDirs[name], base[name]).toFixed(2)),
        base: Boolean(base[name]),
        rest_dir: restDirs[name].map(arms.round),
        now_dir: [nowDir.x, nowDir.y, nowDir.z].map(arms.round),
      });
    }
    const left = arms.posOf('leftHand');
    const right = arms.posOf('rightHand');
    return {
      rows,
      left_hand: [left.x, left.y, left.z].map(arms.round),
      right_hand: [right.x, right.y, right.z].map(arms.round),
    };
  });

  const idleWorst = idle.rows.length
    ? idle.rows.reduce((worst, row) => (row.error_deg > worst.error_deg ? row : worst))
    : { error_deg: 0, bone: '（一条都没量到）' };
  if (idle.rows.length < 20) problems.push(`静止方向只量到 ${idle.rows.length} 根骨骼（应该 20+，说明 rest_dirs 或子骨骼表有问题）`);
  if (idleWorst.error_deg > MAX_DIR_DEG) {
    problems.push(`静止姿势方向不对：${idleWorst.bone} 偏 ${idleWorst.error_deg} 度（上限 ${MAX_DIR_DEG}），现在指 ${idleWorst.now_dir}，应该指 ${idleWorst.rest_dir}`);
  }
  for (const [side, label, position] of [['left', '左', idle.left_hand], ['right', '右', idle.right_hand]]) {
    const absX = Math.abs(position[0]);
    if (Math.sign(position[0]) !== (side === 'left' ? 1 : -1)) {
      problems.push(`静止时${label}手越过了身体中线：x=${position[0]}`);
    }
    if (!(absX > 0.03 && absX < 0.35)) {
      problems.push(`静止时${label}手横向位置异常：x=${position[0]}（应垂在身侧 0.03~0.35）`);
    }
    if (!(position[1] > 0.6 && position[1] < 1.05)) {
      problems.push(`静止时${label}手高度异常：y=${position[1]}（应在肩肘之间下垂的位置）`);
    }
  }

  // ---------------------------------------------------------------- 5 静止时手真的露在外面
  // 方向对、也在画面里，手还是可能被衣服盖住（这个模型的外套又宽又长，静止的手正好落在里面）。
  // 从相机往每根手部骨骼打一条射线：最近命中点如果比骨骼本身近一截，就是被别的东西挡了。
  const HAND_POINTS = [
    'leftHand', 'rightHand',
    'leftMiddleProximal', 'rightMiddleProximal',
    'leftMiddleDistal', 'rightMiddleDistal',
  ];
  const occlusion = await page.evaluate((names) => window.__voxsign.occlusion(names), HAND_POINTS);
  const hiddenPoints = Object.entries(occlusion ?? {})
    .filter(([, row]) => row.occluded)
    .map(([name, row]) => `${name}（最近命中 ${row.nearest_mesh} @ ${row.nearest}m，骨骼在 ${row.bone_distance}m）`);
  if (hiddenPoints.length) {
    problems.push(`静止时这些手部骨骼被别的东西挡住了：${hiddenPoints.join('，')}`);
  }

  // ---------------------------------------------------------------- 4 静止时手在画面里
  const outsideOf = (frame) => frame.filter((entry) => !entry.ndc || Math.abs(entry.ndc[0]) > MAX_NDC || Math.abs(entry.ndc[1]) > MAX_NDC);
  const idleOutside = outsideOf(idleFrame);
  if (idleOutside.length) {
    problems.push(`静止时这些骨骼在画面外（|ndc| > ${MAX_NDC}）：${idleOutside.map((entry) => `${entry.bone} ${entry.ndc ? `[${entry.ndc}]` : '相机背后'}`).join('，')}；取景=${JSON.stringify(view)}`);
  }
  if (view.canvas[1] < 160) problems.push(`数字人画布只有 ${view.canvas[1]}px 高（${view.canvas.join('x')}），太小看不清手语（viewport 1440x900）`);

  // ---------------------------------------------------------------- 3 动作中的骨骼方向 + 手在画面里
  const motion = await page.evaluate(async ([only, fractions, frameNames]) => {
    const arms = window.__arms;
    const player = window.__voxsign.player;
    const Quat = player.bones.get('hips').node.quaternion.constructor;
    const Vec3 = player.bones.get('hips').restPos.constructor;
    const base = window.__voxsign.armBase();
    const posOf = arms.posOf;
    const view = window.__voxsign.view();
    const index = await (await fetch('/motions/index.json')).json();
    const all = index.clips.map((clip) => clip.word);
    const words = only.length ? all.filter((word) => only.includes(word)) : all;
    const missing = only.filter((word) => !all.includes(word));
    const results = [];
    for (const word of words) {
      const data = await (await fetch(`/motions/${encodeURIComponent(word)}.json`)).json();
      const parents = data.parents ?? {};
      const restDirs = data.rest_dirs ?? {};
      const depthOf = (name) => {
        let depth = 0;
        let cursor = parents[name];
        while (cursor) {
          depth += 1;
          cursor = parents[cursor];
        }
        return depth;
      };
      const ordered = data.bones.slice().sort((a, b) => depthOf(a) - depthOf(b));   // 父先于子
      const body = data.body ?? { in: 0, out: data.duration };
      const frames = fractions.map((fraction) => {
        const target = body.in + (body.out - body.in) * fraction;
        let best = data.frames[0];
        for (const frame of data.frames) {
          if (Math.abs(frame.t - target) < Math.abs(best.t - target)) best = frame;
        }
        return best;
      });
      let worst = { error_deg: 0, bone: null, t: null };
      let worstNdc = 0;
      for (const frame of frames) {
        window.__voxsign.poseAt(word, frame.t);
        // poseAt 只改局部四元数，而整段采样是同步跑完的（中途没有 rAF），
        // 不在这里刷一次世界矩阵，读到的就是**上一个采样帧**的位置。
        player.vrm.scene.updateWorldMatrix(true, true);
        const world = new Map();
        for (const bone of ordered) {
          const parentFrame = world.get(parents[bone]) ?? new Quat();
          const local = new Quat().fromArray(frame.bones[bone] ?? [0, 0, 0, 1]);
          const worldFrame = parentFrame.clone().multiply(local);
          world.set(bone, worldFrame);
          const child = player.children.get(bone);
          if (!restDirs[bone] || !child || !player.bones.has(child)) continue;
          const expected = new Vec3().fromArray(restDirs[bone]).applyQuaternion(worldFrame).normalize();
          // 手语准备位：手臂这一串的期望方向要再乘一次 E（和播放端 _buildClip 里的乘法同序）
          if (base[bone]) expected.applyQuaternion(new Quat().fromArray(base[bone])).normalize();
          const actual = posOf(child).sub(posOf(bone)).normalize();
          const deg = Math.acos(Math.min(1, Math.max(-1, actual.dot(expected)))) * (180 / Math.PI);
          if (deg > worst.error_deg) worst = { error_deg: Number(deg.toFixed(2)), bone, t: Number(frame.t.toFixed(3)) };
        }
        for (const entry of arms.frame(view, frameNames)) {
          if (!entry.ndc) { worstNdc = 99; continue; }
          worstNdc = Math.max(worstNdc, Math.abs(entry.ndc[0]), Math.abs(entry.ndc[1]));
        }
      }
      results.push({
        word,
        frames: frames.length,
        bones: ordered.length,
        worst_error_deg: worst.error_deg,
        worst_bone: worst.bone,
        worst_t: worst.t,
        worst_ndc: Number(worstNdc.toFixed(3)),
      });
    }
    return {
      words,
      missing,
      results,
      max_error_deg: results.reduce((top, row) => Math.max(top, row.worst_error_deg), 0),
      max_ndc: results.reduce((top, row) => Math.max(top, row.worst_ndc), 0),
    };
  }, [ONLY, SAMPLE_FRACTIONS, HAND_BONES]);

  if (motion.missing.length) problems.push(`--words 里这些词库中没有：${motion.missing.join(' ')}`);
  if (motion.max_error_deg > MAX_DIR_DEG) {
    const offenders = motion.results
      .filter((row) => row.worst_error_deg > MAX_DIR_DEG)
      .sort((a, b) => b.worst_error_deg - a.worst_error_deg)
      .slice(0, 8)
      .map((row) => `${row.word}@${row.worst_t}s ${row.worst_bone} ${row.worst_error_deg}度`);
    problems.push(`动作中的骨骼方向与片段数据不符（最大 ${motion.max_error_deg} 度，上限 ${MAX_DIR_DEG}）：${offenders.join('；')}`);
  }
  if (motion.max_ndc > MAX_NDC) {
    const offenders = motion.results
      .filter((row) => row.worst_ndc > MAX_NDC)
      .sort((a, b) => b.worst_ndc - a.worst_ndc)
      .slice(0, 8)
      .map((row) => `${row.word} ${row.worst_ndc}`);
    problems.push(`动作中手跑出画面（最大 |ndc| = ${motion.max_ndc}，上限 ${MAX_NDC}）：${offenders.join('；')}`);
  }

  // 手势截图（答辩材料用）：挑一个有动作的词，停在动作主体中间。
  // 先按**默认上半身取景**来一张（就是用户看到的），再切手部特写来一张（看手型）。
  const demoWord = motion.words.includes('谢谢') ? '谢谢' : motion.words[0];
  await page.evaluate((word) => {
    const player = window.__voxsign.player;
    const crop = player.crop.get(word);
    window.__voxsign.poseAt(word, crop ? (crop.in + crop.out) / 2 : 0.45);
  }, demoWord);
  await wait(250);
  await page.screenshot({ path: 'docs/m6-arms-gesture.png' });
  await page.evaluate(() => window.__voxsign.framing('closeup'));
  await wait(250);
  await page.screenshot({ path: 'docs/m6-arms-closeup.png' });

  const report = {
    generated_at: new Date().toISOString(),
    base: BASE,
    viewport: '1440x900',
    max_dir_deg: MAX_DIR_DEG,
    max_ndc: MAX_NDC,
    view,
    idle: {
      bones_checked: idle.rows.length,
      worst: idleWorst,
      rows: idle.rows,
      left_hand: idle.left_hand,
      right_hand: idle.right_hand,
      frame: idleFrame,
      hand_occlusion: occlusion,
    },
    motion: {
      clips: motion.words.length,
      sample_fractions: SAMPLE_FRACTIONS,
      max_error_deg: motion.max_error_deg,
      max_ndc: motion.max_ndc,
      results: motion.results,
      gesture_screenshot_word: demoWord,
    },
    problems,
    errors,
    passed: problems.length === 0 && errors.length === 0,
  };
  fs.writeFileSync('docs/m6-arms-report.json', JSON.stringify(report, null, 2));

  console.log(`取景：${view.mode} 画布 ${view.canvas.join('x')}（舞台 ${view.stage.join('x')}）fov=${view.fov} aspect=${view.aspect}`);
  console.log(`静止姿势：量了 ${idle.rows.length} 根骨骼，最差 ${idleWorst.bone} ${idleWorst.error_deg} 度`);
  console.log(`静止时手的位置：左 x=${idle.left_hand[0]} y=${idle.left_hand[1]}；右 x=${idle.right_hand[0]} y=${idle.right_hand[1]}`);
  console.log(`静止时画面坐标：${idleFrame.map((entry) => `${entry.bone} ${entry.ndc ? `[${entry.ndc}]` : '画外'}`).join('  ')}`);
  console.log(`静止时手是否露在外面：${HAND_POINTS.map((name) => `${name}${occlusion?.[name]?.occluded ? `被挡(${occlusion[name].nearest_mesh})` : '露着'}`).join(' ')}`);
  console.log(`动作中方向：${motion.words.length} 个片段 × ${SAMPLE_FRACTIONS.length} 帧，最大偏差 ${motion.max_error_deg} 度；手最大画面坐标 |ndc| = ${motion.max_ndc}`);
  console.log('控制台报错:', errors.length ? errors.join(' | ') : '(none)');
  console.log('结论:', report.passed ? '通过（手臂 / 骨链）' : `有问题：${problems.join('；')}`);
  console.log('报告: docs/m6-arms-report.json（截图 docs/m6-arms-idle.png / -gesture.png / -closeup.png）');

  await browser.close();
  stop(vite);
  stop(backend);
  process.exit(report.passed ? 0 : 1);
} catch (err) {
  await browser.close();
  stop(vite);
  stop(backend);
  throw err;
}
