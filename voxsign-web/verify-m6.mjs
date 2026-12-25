/**
 * M6 验收（浏览器侧 + 导出产物）：TASKS.md 的 6.3 指拼、6.4 整节课视频**真的成立**。
 *
 * 手臂那一处有 `verify-arms.mjs` 管；"指拼到底能不能打出来""整节课视频到底出没出来"此前只靠翻报告，
 * 这个脚本把它们也变成数字判据。
 *
 *   1. 文本直打走**真后端** —— `window.__voxsign.say('PPT 很重要')` 打的是 `pipeline/server.py`
 *      的 `/api/say`（和语音通道同一个语言层、同一张动作库），动作队列必须是 `FS_P FS_P FS_T 要`，
 *      字幕流里这一条是 `mode=sign`（不是只出字幕的 subtitle_only）。
 *   2. 指拼真打得出来 —— 把队列交给拼接引擎播，在 FS_P / FS_T 的**动作主体中段**读手指骨骼的
 *      世界方向：① 与静止方向至少差 15 度（手真的在拼字母，不是站着不动）；② FS_P 与 FS_T 之间
 *      至少差 10 度（两个字母得是两个手型）；③ 整句从头扫到尾手都不出画（|ndc| ≤ 0.98）。
 *      方向对不上就是"手势畸形"复发——这条和 verify-arms.mjs 一起红。
 *   3. 整节课视频 —— 读 `export-lesson.mjs` 的产物 `docs/m6-export-report.json`：编码器是真的、
 *      文件真的在、帧数与时长对得上、页面没报错。没有产物就是**失败**（`--export` 让本脚本先跑一遍导出）。
 *
 * 采样一律走 `window.__voxsign.*` 钩子（plan / sequence / seekSequence / view），不靠 sleep（M1 立的规矩）。
 *
 *   node verify-m6.mjs                      # 验已有产物
 *   node verify-m6.mjs --export             # 先跑 export-lesson.mjs，再验
 *   node verify-m6.mjs --text "PPT 很重要"   # 换一句话
 */
import { chromium } from 'playwright';
import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';

const ARGS = process.argv.slice(2);
const pick = (name, fallback) => {
  const index = ARGS.indexOf(name);
  return index >= 0 ? ARGS[index + 1] : fallback;
};
const flag = (name) => ARGS.includes(`--${name}`);

const VITE_PORT = Number(pick('--vite-port', '5199'));
const WS_PORT = Number(pick('--ws-port', '8031'));
const PYTHON = process.env.VOXSIGN_PYTHON || 'python';
// 从 import.meta.url 转路径：Windows 上直接读会拿到 /C:/... 这种带前导斜杠的写法。
const HERE = new URL('.', import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, '$1');
const PIPELINE = `${HERE}../pipeline`;
const BASE = `http://localhost:${VITE_PORT}/`;
const WS_URL = `ws://127.0.0.1:${WS_PORT}/ws/session`;
const EXPORT_REPORT = `${HERE}docs/m6-export-report.json`;
const MIN_VIDEO_BYTES = 100 * 1024;

const TEXT = pick('--text', 'PPT 很重要');
const WANT_QUEUE = (pick('--queue', 'FS_P FS_P FS_T 要')).split(/\s+/).filter(Boolean);
const MIN_MOVE_DEG = Number(pick('--min-move-deg', '15'));
const MIN_PAIR_DEG = Number(pick('--min-pair-deg', '10'));
const MAX_NDC = Number(pick('--max-ndc', '0.98'));

// 读方向只能用**有子骨骼的那些**（末端指骨是叶子，位置差量不出方向）：手腕 + 各指的近节 / 中节。
// 拼字母动的就是手腕与手指；"手在不在画面里"另外看手腕与指尖的**位置**。
const MOVE_BONES = [
  'rightHand', 'rightLowerArm', 'leftHand',
  'rightIndexProximal', 'rightIndexIntermediate', 'rightMiddleIntermediate',
  'rightRingProximal', 'rightRingIntermediate',
  'rightLittleProximal', 'rightLittleIntermediate',
  'rightThumbProximal', 'rightThumbMetacarpal',
  'leftIndexIntermediate', 'leftRingIntermediate',
];
const FRAME_BONES = [
  'leftHand', 'rightHand',
  'leftIndexDistal', 'rightIndexDistal',
  'leftThumbDistal', 'rightThumbDistal',
  'leftLittleDistal', 'rightLittleDistal',
];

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

let browser = null;
let page = null;

// 和 verify-arms.mjs 同一套读数：骨骼世界方向、投到画面坐标。（两处各写一份是有意的——验收脚本不互相 import，
// 一处改了不会悄悄把另一处也改了。）
const ARMS_HELPER = `
    window.__m6 = (() => {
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
        return { at, forward, right, up, halfAngle: (view.fov * Math.PI) / 180 / 2 };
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
        frame: (view, names) => {
          player().vrm.scene.updateWorldMatrix(true, true);
          const basis = cameraBasis(view);
          return names.map((name) => ({ bone: name, ndc: ndcOf(name, basis, view) }));
        },
      };
    })();
  `;

try {
  browser = await chromium.launch({ args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader'] });
  page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  page.on('pageerror', (err) => errors.push(`pageerror: ${err.message}`));
  page.on('console', (message) => { if (message.type() === 'error') errors.push(message.text()); });
  page.on('crash', () => errors.push('页面崩了（浏览器进程没了）'));
  await page.goto(`${BASE}?ws=${encodeURIComponent(WS_URL)}`, { waitUntil: 'load' });
  try {
    await page.waitForFunction(() => window.__voxsign?.state?.().ready === true, undefined, { timeout: 120000 });
  } catch (err) {
    // 就绪超时只报"超时"没法查：把状态钩子与控制台一起打出来（以前是外面抛出去，连 vite/后端都不收）。
    const state = await page.evaluate(() => ({
      hook: typeof window.__voxsign,
      ready: window.__voxsign?.state?.().ready ?? null,
      clips: window.__voxsign?.state?.().clips?.length ?? null,
    })).catch((probeErr) => ({ probe_failed: String(probeErr) }));
    throw new Error(`页面 120s 没就绪：${JSON.stringify(state)}；控制台：${errors.join(' | ') || '(none)'}`);
  }
  await page.addScriptTag({ content: ARMS_HELPER });

  // ---------------------------------------------------------------- 1 文本直打（真后端 /api/say）
  const said = await page.evaluate((text) => window.__voxsign.say(text), TEXT);
  const queue = said.queue;
  const head = queue.slice(0, WANT_QUEUE.length);
  if (head.join(' ') !== WANT_QUEUE.join(' ')) {
    problems.push(`${TEXT} 的队列前 ${WANT_QUEUE.length} 个应该是「${WANT_QUEUE.join(' ')}」，实际是「${head.join(' ')}」`);
  }
  // fingerspell 是一串结构（{text, initials, kind, position}），不是字符串
  const spelled = (said.fingerspell ?? []).map((entry) => (typeof entry === 'string' ? entry : entry?.text ?? '')).join(' ');
  if (!spelled.includes('PPT')) {
    problems.push(`语言层没把 PPT 判成指拼：fingerspell=${JSON.stringify(said.fingerspell)}`);
  }
  const subtitles = await page.evaluate(() => window.__voxsign.asr.subtitles());
  const last = subtitles[subtitles.length - 1];
  if (!last || last.source !== 'text' || last.mode !== 'sign') {
    problems.push(`字幕流里最后一条不是"打出来的"：${JSON.stringify(last)}`);
  }

  // ---------------------------------------------------------------- 2 指拼真的打得出来
  const signing = await page.evaluate(async ([words, sampleBones, handBones]) => {
    const arms = window.__m6;
    const player = window.__voxsign.player;
    const restDirs = player._restDirs ?? {};
    // 手语准备位（SIGNING_BASE）：手臂这一串的静止方向是 E·rest_dir，不是 rest_dir 本身。
    // 不乘 E 的话，所有手臂骨骼都会"凭空离静止 20 度"，下面那条"指拼段几乎没动"的判据就永远拍不响。
    const Quat = player.bones.get('hips').node.quaternion.constructor;
    const Vec3 = player.bones.get('hips').restPos.constructor;
    const baseRotation = window.__voxsign.armBase();
    const restDirOf = (bone) => {
      const dir = restDirs[bone];
      if (!dir) return null;
      const base = baseRotation[bone];
      if (!base) return dir;
      return new Vec3().fromArray(dir).applyQuaternion(new Quat().fromArray(base)).toArray();
    };
    const played = window.__voxsign.sequence(words, { rate: 1 });
    if (!played) return null;
    const plan = window.__voxsign.plan(words, { rate: 1 });
    const view = window.__voxsign.view();

    const angleBetween = (a, b) => Math.acos(Math.min(1, Math.max(-1, a[0] * b[0] + a[1] * b[1] + a[2] * b[2]))) * (180 / Math.PI);
    const dirOf = (bone) => {
      const child = player.children.get(bone);
      if (!child) return null;
      const v = arms.posOf(child).sub(arms.posOf(bone)).normalize();
      return [v.x, v.y, v.z];
    };
    const sampleAt = (t) => {
      window.__voxsign.seekSequence(t);
      player.vrm.scene.updateWorldMatrix(true, true);
      const dirs = {};
      for (const bone of sampleBones) {
        const dir = dirOf(bone);
        if (dir) dirs[bone] = dir;
      }
      const frame = arms.frame(view, handBones);
      const ndc = Math.max(...frame.map((entry) => (entry.ndc ? Math.max(Math.abs(entry.ndc[0]), Math.abs(entry.ndc[1])) : 99)));
      return { dirs, ndc: Number(ndc.toFixed(3)) };
    };

    // 每个指拼段的动作主体中段停一次，量"离静止多远"
    const marks = [];
    const firstByWord = new Map();
    for (const seg of plan.segments.filter((entry) => /^FS_/.test(entry.word))) {
      const t = seg.start + seg.body / 2;
      const sample = sampleAt(t);
      let worst = { bone: null, deg: -1 };
      for (const [bone, dir] of Object.entries(sample.dirs)) {
        const rest = restDirOf(bone);
        if (!rest) continue;
        const deg = angleBetween(dir, rest);
        if (deg > worst.deg) worst = { bone, deg: Number(deg.toFixed(2)) };
      }
      marks.push({ word: seg.word, t: Number(t.toFixed(3)), move_deg: worst.deg, worst_bone: worst.bone, ndc: sample.ndc });
      if (!firstByWord.has(seg.word)) firstByWord.set(seg.word, sample.dirs);
    }

    // 两个字母得是两个手型：同侧骨骼逐根比夹角
    const pair = [];
    const seen = [...firstByWord.keys()];
    for (let i = 0; i < seen.length; i += 1) {
      for (let j = i + 1; j < seen.length; j += 1) {
        const a = firstByWord.get(seen[i]);
        const b = firstByWord.get(seen[j]);
        let top = { bone: null, deg: -1 };
        for (const bone of Object.keys(a)) {
          if (!b[bone]) continue;
          const deg = angleBetween(a[bone], b[bone]);
          if (deg > top.deg) top = { bone, deg: Number(deg.toFixed(2)) };
        }
        pair.push({ a: seen[i], b: seen[j], max_deg: top.deg, bone: top.bone });
      }
    }

    // 整句从头扫到尾：方向必须是有限数、手不出画（拼接处的交叉淡化最容易出事）
    const steps = 24;
    let broken = 0;
    let worstNdc = 0;
    for (let i = 0; i <= steps; i += 1) {
      const sample = sampleAt((plan.total * i) / steps);
      worstNdc = Math.max(worstNdc, sample.ndc);
      for (const dir of Object.values(sample.dirs)) {
        if (!dir.every((value) => Number.isFinite(value))) broken += 1;
      }
    }

    return {
      words: plan.words,
      total: Number(plan.total.toFixed(3)),
      segments: plan.segments.map((entry) => ({ word: entry.word, start: Number(entry.start.toFixed(3)), body: Number(entry.body.toFixed(3)) })),
      marks,
      pair,
      sweep: { steps: steps + 1, broken, max_ndc: Number(worstNdc.toFixed(3)) },
      view,
    };
  }, [queue.length ? queue : WANT_QUEUE, MOVE_BONES, FRAME_BONES]);

  if (!signing) {
    problems.push('拼接引擎没能把指拼队列排成时间线（sequence 返回 null）');
  } else {
    if (signing.marks.length !== 3) problems.push(`时间线里的指拼段是 ${signing.marks.length} 个（应该是 3：FS_P FS_P FS_T）`);
    // **每一段**都要动起来，不能只看最像样的那一段：同一个词在一句话里出现两次时（`PPT` = `FS_P FS_P FS_T`），
    // 两段共用同一个 AnimationAction，先出现的那一段曾经被后一段"还没轮到"的状态拉回第 0 帧（静止姿势）——
    // 只看最大值这条会漏掉它。
    const still = signing.marks.filter((row) => row.move_deg < MIN_MOVE_DEG);
    if (still.length) {
      problems.push(`这些指拼段几乎没动（< ${MIN_MOVE_DEG} 度）：${still.map((row) => `${row.word} 离静止 ${row.move_deg} 度（${row.worst_bone}）`).join('；')}——手停着不动，字母就打不出来`);
    }
    const pt = signing.pair.find((row) => [row.a, row.b].sort().join('/') === 'FS_P/FS_T');
    if (!pt) problems.push('时间线里没有 FS_P 与 FS_T 这一对，没法比"两个字母是不是两个手型"');
    else if (pt.max_deg < MIN_PAIR_DEG) {
      problems.push(`FS_P 和 FS_T 差得太少（${pt.max_deg} 度 < ${MIN_PAIR_DEG}）：${pt.bone}——两个字母打成了同一个手型`);
    }
    const worstNdc = Math.max(signing.sweep.max_ndc, ...signing.marks.map((row) => row.ndc));
    if (worstNdc > MAX_NDC) problems.push(`指拼时手跑出画面：|ndc| = ${worstNdc}（上限 ${MAX_NDC}）`);
    if (signing.sweep.broken) problems.push(`整句扫描里有 ${signing.sweep.broken} 个方向不是有限数（拼接处坏了）`);
  }

  // 手势截图（答辩材料用）：把 FS_P 停在动作主体中段
  const fsP = signing?.marks.find((row) => row.word === 'FS_P');
  if (fsP) {
    await page.evaluate((t) => window.__voxsign.seekSequence(t), fsP.t);
    await wait(250);
    await page.screenshot({ path: 'docs/m6-fingerspell.png' });
  }

  // ---------------------------------------------------------------- 3 整节课视频
  if (flag('export')) {
    console.log('先跑一遍 export-lesson.mjs');
    const proc = spawnSync(process.execPath, ['export-lesson.mjs'], { cwd: HERE, stdio: 'inherit' });
    if (proc.status !== 0) problems.push(`export-lesson.mjs 退出码 ${proc.status}：视频没导出来`);
  }

  let exportReport = null;
  if (fs.existsSync(EXPORT_REPORT)) {
    exportReport = JSON.parse(fs.readFileSync(EXPORT_REPORT, 'utf-8'));
  } else {
    problems.push(`没有导出报告 ${EXPORT_REPORT}：先跑 npm run export-lesson（或本脚本加 --export）`);
  }
  if (exportReport) {
    if (!exportReport.encoder) problems.push('导出报告里没有编码器：只出了逐帧图，视频没真的导出来');
    if (!exportReport.output) {
      problems.push('导出报告里 output 是空的');
    } else {
      // 路径兼容：旧报告里是导出机器的绝对路径（换机器就失效），相对路径按本工程解析，
      // 绝对路径不存在时再回退到 docs/<文件名>（同一份产物跟着仓库走时的常见情况）。
      const candidates = [
        path.isAbsolute(exportReport.output) ? exportReport.output : path.resolve(HERE, exportReport.output),
        path.resolve(HERE, 'docs', path.basename(exportReport.output.replace(/\\/g, '/'))),
      ];
      const outPath = candidates.find((p) => fs.existsSync(p));
      if (!outPath) {
        problems.push(`导出报告说视频在 ${exportReport.output}，但文件不在`);
      } else {
        const bytes = fs.statSync(outPath).size;
        if (bytes < MIN_VIDEO_BYTES) problems.push(`视频只有 ${bytes} 字节（< ${MIN_VIDEO_BYTES}），不像有真的画面`);
      }
    }
    if (!(exportReport.frames > 0)) problems.push('导出报告里帧数是 0');
    const expected = exportReport.frames / (exportReport.fps || 30);
    if (Math.abs(expected - Number(exportReport.duration_s)) > 0.2) {
      problems.push(`时长与帧数对不上：${exportReport.frames} 帧 @${exportReport.fps}fps 应该是 ${expected.toFixed(2)}s，报告写 ${exportReport.duration_s}s`);
    }
    if ((exportReport.console_errors ?? []).length) {
      problems.push(`导出时有页面报错：${exportReport.console_errors.join(' | ')}`);
    }
  }

  const report = {
    generated_at: new Date().toISOString(),
    text: TEXT,
    want_queue: WANT_QUEUE,
    min_move_deg: MIN_MOVE_DEG,
    min_pair_deg: MIN_PAIR_DEG,
    max_ndc: MAX_NDC,
    say: { display: said.display, gloss: said.gloss, fingerspell: said.fingerspell, queue, missing: said.missing, total: said.total },
    subtitle: last ?? null,
    signing,
    export: exportReport
      ? {
          output: exportReport.output,
          encoder: exportReport.encoder,
          frames: exportReport.frames,
          duration_s: exportReport.duration_s,
          fps: exportReport.fps,
          lesson: exportReport.lesson,
          fingerspell_sentences: (exportReport.sentences ?? []).filter((row) => (row.fingerspell ?? []).length).map((row) => row.text),
        }
      : null,
    problems,
    errors,
    passed: problems.length === 0 && errors.length === 0,
  };
  fs.writeFileSync('docs/m6-report.json', JSON.stringify(report, null, 2));

  console.log(`文本直打：${said.display} -> ${queue.join(' ')}（指拼 ${spelled || '(无)'}）`);
  if (signing) {
    console.log(`指拼停留帧：${signing.marks.map((row) => `${row.word} 离静止 ${row.move_deg} 度（${row.worst_bone}，|ndc| ${row.ndc}）`).join('；')}`);
    console.log(`FS_P vs FS_T：${signing.pair.map((row) => `${row.a}/${row.b} ${row.max_deg} 度`).join('；')}`);
    console.log(`整句扫描：${signing.sweep.steps} 帧，最大 |ndc| ${signing.sweep.max_ndc}`);
  }
  console.log(`整节课视频：${exportReport?.output ?? '（没有）'}（${exportReport?.frames ?? 0} 帧 / ${exportReport?.duration_s ?? 0}s）`);
  console.log('控制台报错:', errors.length ? errors.join(' | ') : '(none)');
  console.log('结论:', report.passed ? '通过（M6 指拼 + 导出）' : `有问题：${problems.join('；')}`);
  console.log('报告: docs/m6-report.json（截图 docs/m6-fingerspell.png）');

  await browser.close();
  stop(vite);
  stop(backend);
  process.exit(report.passed ? 0 : 1);
} catch (err) {
  if (browser) await browser.close();
  stop(vite);
  stop(backend);
  throw err;
}
