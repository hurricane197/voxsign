/**
 * M1 的自动化验收（浏览器侧）。
 *
 * 它证明"片段真的驱动了数字人"，但**不能代替真人盲测**：
 * 机器能验证"动作确实发生了、5 个动作互不相同、结束回到静止姿势"，
 * 却没法判断动作像不像那个词——那必须由不懂手语的人来猜（见界面上的"盲测模式"）。
 *
 * 用法：
 *   node verify-m1.mjs                 # 自己起 vite dev，跑完自动关
 *   node verify-m1.mjs --url http://localhost:5173
 */
import { chromium } from 'playwright';
import { spawn } from 'node:child_process';
import fs from 'node:fs';

const args = process.argv.slice(2);
const urlArg = args.indexOf('--url');
const baseUrl = urlArg >= 0 ? args[urlArg + 1] : 'http://localhost:5183/';

const QUAT_BONES = [
  'rightHand', 'leftHand',
  'rightUpperArm', 'rightLowerArm', 'leftUpperArm', 'leftLowerArm',
  'rightIndexProximal', 'rightIndexIntermediate', 'rightIndexDistal',
  'rightThumbProximal', 'rightThumbDistal',
  'rightMiddleProximal', 'rightRingProximal', 'rightLittleProximal',
  'leftIndexProximal', 'leftMiddleProximal',
];

function quatAngle(a, b) {
  const dot = Math.abs(a[0] * b[0] + a[1] * b[1] + a[2] * b[2] + a[3] * b[3]);
  return (2 * Math.acos(Math.min(1, dot)) * 180) / Math.PI;
}

function maxAngle(snapA, snapB, pick = (entry) => entry.local) {
  let worst = { deg: 0, bone: null };
  for (const bone of Object.keys(snapA)) {
    const deg = quatAngle(pick(snapA[bone]), pick(snapB[bone]));
    if (deg > worst.deg) worst = { deg, bone };
  }
  return worst;
}

async function ensureServer() {
  if (urlArg >= 0) return null;
  const child = spawn('npm', ['run', 'dev', '--', '--port', '5183', '--strictPort'], {
    cwd: new URL('.', import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, '$1'),
    shell: true,
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  const started = Date.now();
  while (Date.now() - started < 60000) {
    try {
      const res = await fetch(baseUrl);
      if (res.ok) return child;
    } catch {
      /* 还没起来 */
    }
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
  child.kill();
  throw new Error('vite dev 起不来（60s 超时）');
}

const server = await ensureServer();
fs.mkdirSync('docs', { recursive: true });

const browser = await chromium.launch({
  args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader'],
});
const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });

const errors = [];
page.on('console', (m) => {
  if (m.type() === 'error') errors.push(m.text());
});
page.on('pageerror', (e) => errors.push('pageerror: ' + e.message));

await page.goto(baseUrl, { waitUntil: 'load' });
await page.waitForFunction(() => window.__voxsign?.state?.().ready === true, { timeout: 60000 });

const state = await page.evaluate(() => window.__voxsign.state());
const problems = [];
// M1 的词是这 5 个；M2 把库扩到 80 个词之后，这里只验这 5 个（库整体的检查在 verify-m2.mjs），
// 所以验收口径从"库里正好 5 个片段"改成"这 5 个词在库里、而且都能驱动数字人"。
const M1_WORDS = ['我', '你', '谢谢', '学习', '学校'];
const missingM1 = M1_WORDS.filter((word) => !state.words.includes(word));
if (missingM1.length > 0) problems.push(`库里缺少 M1 的词：${missingM1.join(' ')}`);
const clips = state.clips.filter((clip) => M1_WORDS.includes(clip.word));
if (clips.length !== M1_WORDS.length) problems.push(`M1 的片段只找到 ${clips.length}/${M1_WORDS.length} 个`);
for (const clip of clips) {
  if (!clip.tracks || clip.tracks < 30) problems.push(`${clip.word} 只有 ${clip.tracks} 条轨道`);
  if (!(clip.duration > 0.5)) problems.push(`${clip.word} 时长异常：${clip.duration}`);
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function snapshot() {
  return page.evaluate((names) => window.__voxsign.snapshot(names), QUAT_BONES);
}

const report = { generated_at: new Date().toISOString(), url: baseUrl, clips: [], distinctness: [], errors, passed: true };
const peakPoses = {};
const SAMPLE_FRACTIONS = [0, 0.2, 0.35, 0.5, 0.65, 0.8, 1.0];

async function poseAt(word, time) {
  return page.evaluate(([w, t]) => window.__voxsign.poseAt(w, t), [word, time]);
}

for (const clip of clips) {
  const word = clip.word;
  // 采样用"把动作停在指定时刻"的方式，不靠 sleep，结果才可复现
  const samples = [];
  for (const fraction of SAMPLE_FRACTIONS) {
    await poseAt(word, clip.duration * fraction);
    samples.push(await snapshot());
  }
  const start = samples[0];
  let peak = { deg: 0, bone: null, index: 0 };
  samples.forEach((snap, index) => {
    const diff = maxAngle(start, snap);
    if (diff.deg > peak.deg) peak = { ...diff, index };
  });
  await poseAt(word, clip.duration * SAMPLE_FRACTIONS[peak.index]);
  await sleep(150);
  await page.screenshot({ path: `docs/m1-${word}.png` });

  const settle = maxAngle(start, samples[samples.length - 1]);
  const rawMoved = maxAngle(start, samples[peak.index], (entry) => entry.raw ?? entry.local);
  const profile = samples.map((snap) => Number(maxAngle(start, snap).deg.toFixed(1)));
  const entry = {
    word,
    tracks: clip.tracks,
    duration: clip.duration,
    source: clip.source,
    max_motion_deg: Number(peak.deg.toFixed(1)),
    strongest_bone: peak.bone,
    profile_deg: profile,
    raw_bone_motion_deg: Number(rawMoved.deg.toFixed(1)),
    returns_to_rest_deg: Number(settle.deg.toFixed(1)),
    geometry_ok: true,
  };
  if (peak.deg < 15) {
    entry.geometry_ok = false;
    problems.push(`${word} 几乎没有动作（${peak.deg.toFixed(1)} 度）`);
  }
  if (settle.deg > 12) {
    entry.geometry_ok = false;
    problems.push(`${word} 播完没回到静止姿势（差 ${settle.deg.toFixed(1)} 度）`);
  }
  if (rawMoved.deg < 5) {
    entry.geometry_ok = false;
    problems.push(`${word} 归一化骨骼动了但原始骨骼没动，姿态没传到模型上`);
  }
  peakPoses[word] = samples[peak.index];
  report.clips.push(entry);
}

// 区分度：5 个动作如果在骨骼上长得一样，盲测就没有意义
const words = report.clips.map((c) => c.word);
for (let i = 0; i < words.length; i += 1) {
  for (let j = i + 1; j < words.length; j += 1) {
    const diff = maxAngle(peakPoses[words[i]], peakPoses[words[j]]);
    report.distinctness.push({
      pair: `${words[i]}/${words[j]}`,
      max_bone_diff_deg: Number(diff.deg.toFixed(1)),
      bone: diff.bone,
    });
  }
}
const weak = report.distinctness.filter((p) => p.max_bone_diff_deg < 10);
if (weak.length > 0) {
  problems.push(`动作区分度不足：${weak.map((p) => `${p.pair} ${p.max_bone_diff_deg} 度`).join('，')}`);
}

// 顺序播放：M1 只要求"能连着放完"，无缝拼接是 M2 任务 2.2
await poseAt(clips[0].word, 0);
const restRef = await snapshot();
await page.evaluate((words) => window.__voxsign.sequence(words), M1_WORDS);
await sleep(500);
await page.screenshot({ path: 'docs/m1-sequence.png' });
// 真实时间播放也要能动（上面的采样是"暂停求值"，不能证明 rAF 循环是活的）
// M2 之后顺序播放走的是"时间线"，不是单个 AnimationAction，所以读进度要优先读时间线。
const live = await page.evaluate(() => {
  const sequence = window.__voxsign.sequenceState?.();
  if (sequence) {
    const active = sequence.segments.filter((segment) => segment.weight > 0.001);
    return { time: sequence.time, clip: active.map((segment) => segment.word).join('+') || null };
  }
  return {
    time: window.__voxsign.player.current?.time ?? 0,
    clip: window.__voxsign.player.current?.getClip?.().name ?? null,
  };
});
await page.waitForFunction(() => window.__voxsign.player.isPlaying === false, null, { timeout: 40000 });
const afterSequence = await snapshot();
const sequenceSettle = maxAngle(restRef, afterSequence);
report.sequence = {
  words: words.length,
  settle_deg: Number(sequenceSettle.deg.toFixed(1)),
  live_playback_time: Number(live.time.toFixed(2)),
  live_playback_clip: live.clip,
};
if (live.time < 0.15) problems.push(`顺序播放时动作时间只走到 ${live.time.toFixed(2)}s，rAF 播放循环可能没在跑`);
if (sequenceSettle.deg > 25) {
  problems.push(`顺序播放结束后姿势离静止态差 ${sequenceSettle.deg.toFixed(1)} 度`);
}

report.problems = problems;
report.passed = problems.length === 0 && errors.length === 0;
fs.writeFileSync('docs/m1-report.json', JSON.stringify(report, null, 2));

console.log('词'.padEnd(6), '轨道'.padStart(5), '时长'.padStart(6), '动作幅度'.padStart(8), '回静止'.padStart(7), '原始骨骼'.padStart(8), ' 最强骨骼');
for (const clip of report.clips) {
  console.log(
    clip.word.padEnd(6),
    String(clip.tracks).padStart(5),
    clip.duration.toFixed(2).padStart(6),
    `${clip.max_motion_deg} 度`.padStart(8),
    `${clip.returns_to_rest_deg} 度`.padStart(7),
    `${clip.raw_bone_motion_deg} 度`.padStart(8),
    ` ${clip.strongest_bone}`,
  );
}
console.log('两两区分度:', report.distinctness.map((p) => `${p.pair}=${p.max_bone_diff_deg}`).join(', '));
console.log('顺序播放回静止:', report.sequence.settle_deg, '度');
console.log('控制台报错:', errors.length ? errors.join(' | ') : '(none)');
console.log('结论:', report.passed ? '通过（浏览器侧）' : `有问题：${problems.join('；')}`);
console.log('报告: docs/m1-report.json（截图 docs/m1-*.png）');
console.log('提醒: 这只证明"动作真的发生了"，动作像不像词必须靠真人盲测（界面上的盲测模式）。');

await browser.close();
if (server) server.kill();
process.exit(report.passed ? 0 : 1);
