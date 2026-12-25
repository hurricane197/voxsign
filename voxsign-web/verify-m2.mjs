/**
 * M2 的自动化验收（浏览器侧）。
 *
 * 验的是 TASKS.md M2 的三条交付：
 *   2.1 动作库 —— 库里真的有 80 个词（M6.3 之后另有 36 个手指字母段），且每个片段都带"动作主体窗口"（body）；
  *   2.2 拼接引擎 —— 8–10 个词的句子：无空档、过渡 0.15–0.35s、权重互补、
 *       语速系数按比例缩放时长，**逐帧不出现抽搐**（用单个词的自然速度做基线，
 *       拼接后的最大单帧角变化不得明显超过它）；词间是"手语区 → 手语区"
 *       的直接过渡（真人一句话只抬一次手），接缝处手必须还抬在胸前；
 *   2.3 非手部通道 —— 疑问/否定/程度真的驱动了表情与头部，三段互相不同，
 *       而且标记之外的时间段不该有残留表情。
 *
 * 一切采样都走 seekSequence(t)（把时间线停在指定时刻），不靠 sleep：
 * 页面卡不卡都不影响测出来的数字，结论才可复现——这是 M1 踩过坑之后立的规矩。
 *
 * 用法：
 *   node verify-m2.mjs                 # 自己起 vite dev，跑完自动关
 *   node verify-m2.mjs --url http://localhost:5173
 */
import { chromium } from 'playwright';
import { spawn } from 'node:child_process';
import fs from 'node:fs';

const args = process.argv.slice(2);
const urlArg = args.indexOf('--url');
const baseUrl = urlArg >= 0 ? args[urlArg + 1] : 'http://localhost:5184/';
const STEP = 1 / 60; // 逐帧检查的步长（秒），按 60fps 近似 rAF

const QUAT_BONES = [
  'rightHand', 'leftHand',
  'rightUpperArm', 'rightLowerArm', 'leftUpperArm', 'leftLowerArm',
  'rightIndexProximal', 'rightIndexDistal', 'rightThumbProximal',
  'rightMiddleProximal', 'rightRingProximal', 'rightLittleProximal',
  'leftIndexProximal', 'leftMiddleProximal',
  'head', 'neck',
];

const SEQUENCE = ['一起', '老师', '今天', '上课', '说', '问题', '答案', '我', '不懂', '为什么'];
const MARKERS = { 疑问: 'question', 否定: 'negation', 程度: 'strong' };
const CANDIDATES = {
  question: ['surprised', 'browInnerUp', 'browOuterUp'],
  negation: ['angry', 'browDown'],
  strong: ['aa', 'jawOpen', 'oh', 'ou'],
};

function quatAngle(a, b) {
  const dot = Math.abs(a[0] * b[0] + a[1] * b[1] + a[2] * b[2] + a[3] * b[3]);
  return (2 * Math.acos(Math.min(1, dot)) * 180) / Math.PI;
}

function maxAngle(a, b, pick = (entry) => entry.local) {
  let worst = { deg: 0, bone: null };
  for (const bone of Object.keys(a)) {
    if (!b[bone]) continue;
    const deg = quatAngle(pick(a[bone]), pick(b[bone]));
    if (deg > worst.deg) worst = { deg, bone };
  }
  return worst;
}

async function ensureServer() {
  if (urlArg >= 0) return null;
  const child = spawn('npm', ['run', 'dev', '--', '--port', '5184', '--strictPort'], {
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

const problems = [];
const report = { generated_at: new Date().toISOString(), url: baseUrl, step_seconds: STEP, problems, errors, passed: true };

// ---------------------------------------------------------------- 2.1 动作库
const state = await page.evaluate(() => window.__voxsign.state());
report.library = { words: state.words.length, clips: state.clips.length, sources: [...new Set(state.clips.map((c) => String(c.source).split(':')[0]))] };
// M6.3 把 36 个手指字母段（FS_A…FS_Z / FS_0…FS_9）放进了同一个动作库，所以这里不再写死"正好 80"：
// **词**片段的 80 是 M2 任务 2.1 的底线（只能多不能少），指拼段单独点个数。
const wordClips = state.clips.filter((clip) => !clip.word.startsWith('FS_'));
const letterClips = state.clips.filter((clip) => clip.word.startsWith('FS_'));
report.library = { ...report.library, word_clips: wordClips.length, letter_clips: letterClips.length };
if (wordClips.length < 80) problems.push(`动作库的词片段只有 ${wordClips.length} 个，M2 任务 2.1 要求 ≥80`);
if (letterClips.length !== 0 && letterClips.length !== 36) problems.push(`手指字母段 ${letterClips.length} 个（M6 任务 6.3 应是 36 个）`);
for (const clip of state.clips) {
  if (!(clip.duration > 0.5)) problems.push(`${clip.word} 时长异常：${clip.duration}`);
  if (!clip.tracks || clip.tracks < 30) problems.push(`${clip.word} 只有 ${clip.tracks} 条轨道`);
}

// ---------------------------------------------------------------- 2.2 拼接引擎
const planAt = (rate) => page.evaluate(([words, r]) => window.__voxsign.plan(words, { rate: r, crossFade: 0.2 }), [SEQUENCE, rate]);
const plan = await planAt(1);
report.sequence = { words: plan.words, total: Number(plan.total.toFixed(3)), crossFade: plan.crossFade, segments: plan.segments.map((s) => ({ word: s.word, start: Number(s.start.toFixed(3)), body: Number(s.body.toFixed(3)), tail: Number(s.tail.toFixed(3)), fadeIn: Number(s.fadeIn.toFixed(3)), in: Number(s.in.toFixed(3)) })) };

if (plan.missing.length) problems.push(`句子里有库里没有的词：${plan.missing.join(' ')}`);
if (plan.segments[0].in !== 0) problems.push('第一个片段应从静止帧起手（in = 0）');
for (let i = 1; i < plan.segments.length; i += 1) {
  const prev = plan.segments[i - 1];
  const seg = plan.segments[i];
  const expected = prev.start + prev.body - seg.fadeIn;
  if (Math.abs(expected - seg.start) > 1e-6) problems.push(`第 ${i + 1} 段起点与重叠量对不上（${seg.start} vs ${expected.toFixed(4)}）`);
  // 过渡上限从 0.25s 放宽到 0.35s（自然感改）：手语区→手语区的接缝两侧姿势
  // 可能差上百度，0.2s 会冲到 900°/s，远超真人打手语的极限（400–600°/s，
  // pipeline/motion_filter.py 的速度依据），这类接缝拉长到 0.3s。
  if (seg.fadeIn < 0.15 || seg.fadeIn > 0.35) problems.push(`第 ${i + 1} 段过渡 ${seg.fadeIn.toFixed(3)}s 不在 0.15–0.35s`);
  // 动作主体上限从 2.5s 放宽到 3.5s（M6 改）：M5 的手型按关节角重建、M6.3 的 mix() 之后，
  // 占位合成素材的二音节词普遍长到 2.5–3.3s（实测 80 个词：中位数 2.13s、最长 3.3s，21 个超过 2.5s）。
  // 真人素材仍按 pipeline/raw/README.md 的录制规范要求（≤2.5s/词）——那一条由 build_clips 的质检管。
  if (!(seg.body > 0.3 && seg.body < 3.5)) problems.push(`第 ${i + 1} 段动作主体 ${seg.body.toFixed(2)}s 不合理`);
  // 静止首尾的**大头**在重定向时就被 trim 切掉了，body 窗口只负责把剩下那点静止 pad
  // 从"动作主体"里剔出去。手语区起手的词（enterMid，见 motionPlayer.HOLD_WINDOW）
  // 前导是"从静止抬到胸前"那一段，被切掉是本意，只做合理性检查。
  if (seg.enterMid) {
    if (!(seg.in > 0 && seg.in <= 0.7)) problems.push(`第 ${i + 1} 段手语区起手点 ${seg.in.toFixed(3)}s 不合理`);
  } else if (!(seg.in >= 0 && seg.in <= 0.2)) {
    problems.push(`第 ${i + 1} 段前导 ${seg.in.toFixed(3)}s 超出预期（重定向应该已经切掉静止首尾）`);
  }
  if (!(seg.out <= seg.end + 1e-6)) problems.push(`第 ${i + 1} 段动作主体越过了片段末尾（out=${seg.out} end=${seg.end}）`);
}

// 静止姿势参照：单词语段的第 0 帧就是静止帧（重定向的差值旋转在这里恒等）
const restSnap = await page.evaluate(([names]) => {
  window.__voxsign.poseAt('我', 0);
  return window.__voxsign.snapshot(names);
}, [QUAT_BONES]);

// 单词语速基线：拼接后的单帧角变化不能明显超过它
async function maxStepOfWord(word) {
  const clip = state.clips.find((c) => c.word === word);
  let previous = null;
  let worst = 0;
  for (let t = 0; t <= clip.duration + 1e-6; t += STEP) {
    const snap = await page.evaluate(([w, time, names]) => {
      window.__voxsign.poseAt(w, time);
      return window.__voxsign.snapshot(names);
    }, [word, Math.min(t, clip.duration), QUAT_BONES]);
    if (previous) worst = Math.max(worst, maxAngle(previous, snap).deg);
    previous = snap;
  }
  return worst;
}

const baseline = { max_deg: 0 };
for (const word of new Set(SEQUENCE)) {
  const deg = await maxStepOfWord(word);
  if (deg > baseline.max_deg) baseline.max_deg = deg;
  baseline[word] = Number(deg.toFixed(1));
}
const stepLimit = Math.max(baseline.max_deg * 1.6, 10);

// 接缝姿势（自然感改版）：真人打手语一句话只抬一次手，词与词之间手停在胸前
// 手语区直接过渡。所以判据从旧版的"接缝两侧离静止不远（回静止拼接）"改成了：
//   * 手语区起手（enterMid）的词：起手处离静止必须**远**（≥15°，手已经在空中）；
//   * 切走了回位（cutReturn）的词：收势处离静止必须**远**（≥20°，手没放下去）；
//   * 其余（首词起手 / 小动作兜底 / 末词收势）：保持旧判据，离静止 ≤20°。
const seam = [];
for (const seg of plan.segments) {
  const inPose = await page.evaluate(([w, time, names]) => {
    window.__voxsign.poseAt(w, time);
    return window.__voxsign.snapshot(names);
  }, [seg.word, seg.in, QUAT_BONES]);
  const outPose = await page.evaluate(([w, time, names]) => {
    window.__voxsign.poseAt(w, time);
    return window.__voxsign.snapshot(names);
  }, [seg.word, Math.min(seg.out, seg.end), QUAT_BONES]);
  const entry = {
    word: seg.word,
    enter_mid: seg.enterMid,
    cut_return: seg.cutReturn,
    in_deg: Number(maxAngle(restSnap, inPose).deg.toFixed(1)),
    out_deg: Number(maxAngle(restSnap, outPose).deg.toFixed(1)),
  };
  if (seg.enterMid) {
    if (entry.in_deg < 15) problems.push(`${seg.word} 手语区起手离静止仅 ${entry.in_deg} 度（词间手放下去了）`);
  } else if (entry.in_deg > 20) {
    problems.push(`${seg.word} 起手姿势离静止 ${entry.in_deg} 度，交叉淡化会从动作半途开始`);
  }
  if (seg.cutReturn) {
    if (entry.out_deg < 20) problems.push(`${seg.word} 收势离静止仅 ${entry.out_deg} 度（词间应保持手语区，手没抬住）`);
  } else if (entry.out_deg > 20) {
    problems.push(`${seg.word} 收势姿势离静止 ${entry.out_deg} 度，交叉淡化会从动作半途结束`);
  }
  seam.push(entry);
}
report.seam = seam;

// 逐帧采样之前先把句子跑起来：seekSequence 用的是当前时间线
await page.evaluate((text) => window.__voxsign.gloss(text), SEQUENCE.join(' '));

// 重叠区权重互补：两段权重和必须是 1（否则混合会塌回静止姿势，看起来就是"顿一下"）
// 顺手量接缝中点的姿势：手语区→手语区的过渡，手必须还抬在胸前（离静止 ≥12°）——
// 这条就是"一句话只抬一次手"的直接验收。
const seamMid = [];
for (let i = 1; i < plan.segments.length; i += 1) {
  const seg = plan.segments[i];
  const mid = seg.start + seg.fadeIn / 2;
  const out = await page.evaluate(([time, names]) => {
    const seq = window.__voxsign.seekSequence(time);
    return { weights: seq.sequence.segments.map((s) => s.weight), snap: window.__voxsign.snapshot(names) };
  }, [mid, QUAT_BONES]);
  const sum = out.weights[i - 1] + out.weights[i];
  if (Math.abs(sum - 1) > 0.02) problems.push(`第 ${i}/${i + 1} 段重叠区权重和 ${sum.toFixed(3)} ≠ 1`);
  if (Math.min(out.weights[i - 1], out.weights[i]) < 0.05) problems.push(`第 ${i}/${i + 1} 段重叠区有一侧权重几乎为 0（没有真正融合）`);
  if (plan.segments[i - 1].cutReturn && seg.enterMid) {
    const deg = maxAngle(restSnap, out.snap).deg;
    seamMid.push({ seam: `${plan.segments[i - 1].word}→${seg.word}`, deg: Number(deg.toFixed(1)) });
    if (deg < 12) problems.push(`第 ${i}/${i + 1} 段接缝中点手掉出 手语区（离静止仅 ${deg.toFixed(1)} 度，词间把手放下了）`);
  }
}
report.seam_mid = seamMid;

// 语速系数：墙上时长必须按比例缩放
const bodySum = (p) => p.segments.reduce((sum, seg) => sum + seg.body, 0) + p.segments[p.segments.length - 1].tail;
const slow = await planAt(0.6);
const fast = await planAt(1.6);
const scaled = { slow: Number((bodySum(slow) * 0.6).toFixed(3)), normal: Number((bodySum(plan) * 1).toFixed(3)), fast: Number((bodySum(fast) * 1.6).toFixed(3)) };
if (Math.abs(scaled.slow - scaled.normal) > 0.05 || Math.abs(scaled.fast - scaled.normal) > 0.05) {
  problems.push(`语速系数没有按比例缩放时长：${JSON.stringify(scaled)}`);
}
report.rate_control = { slow_total: Number(slow.total.toFixed(3)), normal_total: Number(plan.total.toFixed(3)), fast_total: Number(fast.total.toFixed(3)), scaled };

// 整句逐帧扫描：既查"抽搐"，也查结尾有没有回到静止姿势。
// 抽搐判据分两个区间：词与词的接缝里是"远姿态过渡"（两侧姿势可能差上百度，
// 速度本来就快——真人打手语词间过渡峰值就是 400–600°/s，见 pipeline/motion_filter.py），
// 按真人极限 × 与基线相同的 1.6 容差判；接缝之外仍是"拼接不能明显超过单词基线"的旧判据。
const seamSpans = [];
for (let i = 1; i < plan.segments.length; i += 1) {
  const seg = plan.segments[i];
  if (plan.segments[i - 1].cutReturn && seg.enterMid) {
    seamSpans.push([seg.start - 0.02, seg.start + seg.fadeIn + 0.02]);
  }
}
const inSeam = (t) => seamSpans.some(([a, b]) => t >= a && t <= b);
const seamStepLimit = Math.max(stepLimit, (600 * 1.6 * STEP));
let previous = null;
let worstStep = { deg: 0, at: 0, bone: null, seam: false };
for (let t = 0; t <= plan.total + 1e-6; t += STEP) {
  const at = Math.min(t, plan.total);
  const snap = await page.evaluate(([time, names]) => {
    window.__voxsign.seekSequence(time);
    return window.__voxsign.snapshot(names);
  }, [at, QUAT_BONES]);
  if (previous) {
    const diff = maxAngle(previous, snap);
    const seam = inSeam(at);
    const limit = seam ? seamStepLimit : stepLimit;
    if (diff.deg > limit) problems.push(`拼接出现抽搐：单帧最大角变化 ${diff.deg.toFixed(1)} 度${seam ? '（词间过渡区）' : ''}超上限 ${limit.toFixed(1)} 度，在 ${at.toFixed(2)}s 的 ${diff.bone}`);
    if (diff.deg > worstStep.deg) worstStep = { deg: Number(diff.deg.toFixed(1)), at: Number(at.toFixed(2)), bone: diff.bone, seam };
  }
  previous = snap;
}
const settle = maxAngle(restSnap, previous);
report.continuity = { samples: Math.ceil(plan.total / STEP), worst_step_deg: worstStep, baseline_deg: Number(baseline.max_deg.toFixed(1)), step_limit_deg: Number(stepLimit.toFixed(1)), seam_step_limit_deg: Number(seamStepLimit.toFixed(1)), seam_spans: seamSpans.map(([a, b]) => [Number(a.toFixed(2)), Number(b.toFixed(2))]), returns_to_rest_deg: Number(settle.deg.toFixed(1)), baseline_by_word: baseline };
if (settle.deg > 10) problems.push(`整句播完没回到静止姿势（差 ${settle.deg.toFixed(1)} 度）`);

// ---------------------------------------------------------------- 2.3 非手部通道
const nonManualMap = await page.evaluate(() => window.__voxsign.nonManualMap());
report.non_manual_map = nonManualMap;

async function sampleExpression(label) {
  const text = `老师 今天 上课 说 问题 我 不懂 [${label}]`;
  const planE = await page.evaluate((value) => window.__voxsign.gloss(value), text);
  const span = planE.spans[0];
  const before = await page.evaluate(([time]) => window.__voxsign.seekSequence(time).nonManual, [Math.max(0, span.start - 0.3)]);
  const samples = [];
  for (let i = 0; i <= 20; i += 1) {
    const t = span.start + ((span.end - span.start) * i) / 20;
    samples.push(await page.evaluate((time) => window.__voxsign.seekSequence(time).nonManual, t));
  }
  const mid = samples[Math.floor(samples.length / 2)];
  await page.evaluate((time) => window.__voxsign.seekSequence(time), (span.start + span.end) / 2);
  await page.screenshot({ path: `docs/m2-${MARKERS[label]}.png` });
  return { span, before, samples, mid, text };
}

const expression = {};
for (const label of Object.keys(MARKERS)) {
  const type = MARKERS[label];
  const result = await sampleExpression(label);
  const peak = (samples, names) => Math.max(0, ...samples.flatMap((s) => names.map((n) => s.expressions[n] ?? 0)));
  const pick = (samples, names) => {
    const hits = samples.flatMap((s) => names.map((n) => [n, s.expressions[n] ?? 0]));
    return hits.sort((a, b) => b[1] - a[1])[0];
  };
  const yaws = result.samples.map((s) => s.head.yaw);
  const pitches = result.samples.map((s) => s.head.pitch);
  const entry = {
    label,
    semantics: nonManualMap.find((m) => m.type === type).semantics,
    span: { start: Number(result.span.start.toFixed(3)), end: Number(result.span.end.toFixed(3)) },
    peak_expression: pick(result.samples, CANDIDATES[type]),
    peak_any_expression: Number(peak(result.samples, Object.keys(result.mid.expressions)).toFixed(3)),
    head_yaw_range: [Number(Math.min(...yaws).toFixed(2)), Number(Math.max(...yaws).toFixed(2))],
    head_pitch_range: [Number(Math.min(...pitches).toFixed(2)), Number(Math.max(...pitches).toFixed(2))],
    before_span: result.before.expressions,
    mid_expressions: result.mid.expressions,
    missing: result.mid.missing,
  };
  const [name, value] = entry.peak_expression;
  if (!(value > 0.2)) problems.push(`${label} 没有驱动表情（最高 ${name}=${value}）`);
  if (Object.keys(result.before.expressions).length > 0) problems.push(`${label} 在标记之前就有残留表情：${JSON.stringify(result.before.expressions)}`);
  if (type === 'question' && !(entry.head_pitch_range[0] < -2)) problems.push(`疑问句头部没有前倾（pitch 范围 ${entry.head_pitch_range}）`);
  if (type === 'negation' && !(entry.head_yaw_range[0] < -3 && entry.head_yaw_range[1] > 3)) problems.push(`否定句没有摇头（yaw 范围 ${entry.head_yaw_range}）`);
  if (type === 'strong' && !(entry.head_pitch_range[1] > 1)) problems.push(`程度强没有头部后仰（pitch 范围 ${entry.head_pitch_range}）`);
  expression[type] = entry;
}
report.expression = expression;

// 三段之间必须真的不一样（否则"疑问/否定能看出表情差异"这条验收就没过）
const mids = Object.entries(expression);
for (let i = 0; i < mids.length; i += 1) {
  for (let j = i + 1; j < mids.length; j += 1) {
    const [typeA, a] = mids[i];
    const [typeB, b] = mids[j];
    const names = new Set([...Object.keys(a.mid_expressions), ...Object.keys(b.mid_expressions)]);
    const exprDiff = Math.max(0, ...[...names].map((n) => Math.abs((a.mid_expressions[n] ?? 0) - (b.mid_expressions[n] ?? 0))));
    const headDiff = Math.max(
      Math.abs(a.head_pitch_range[0] - b.head_pitch_range[0]),
      Math.abs(a.head_pitch_range[1] - b.head_pitch_range[1]),
      Math.abs(a.head_yaw_range[0] - b.head_yaw_range[0]),
      Math.abs(a.head_yaw_range[1] - b.head_yaw_range[1]),
    );
    if (!(exprDiff > 0.05 || headDiff > 3)) {
      problems.push(`${typeA} 与 ${typeB} 的非手部通道几乎一样（表情差 ${exprDiff.toFixed(3)}，头部差 ${headDiff.toFixed(2)} 度）`);
    }
  }
}

report.expression_distinct = Object.fromEntries(Object.entries(expression).map(([k, v]) => [k, { peak: v.peak_expression, yaw: v.head_yaw_range, pitch: v.head_pitch_range }]));

report.problems = problems;
report.passed = problems.length === 0 && errors.length === 0;
fs.writeFileSync('docs/m2-report.json', JSON.stringify(report, null, 2));

console.log(`动作库: ${report.library.words} 词 / ${report.library.clips} 片段 / 来源 ${report.library.sources.join(',')}`);
console.log(`拼接: ${plan.words.length} 词，总时长 ${plan.total.toFixed(2)}s，过渡 ${plan.crossFade}s`);
console.log('  片段:', report.sequence.segments.map((s) => `${s.word}@${s.start}(+${s.body},fade${s.fadeIn})`).join(' '));
console.log(`  逐帧单步最大角变化 ${worstStep.deg} 度 @${worstStep.at}s(${worstStep.bone})，单词语速基线 ${baseline.max_deg.toFixed(1)} 度，上限 ${stepLimit.toFixed(1)} 度`);
console.log(`  句尾回静止差 ${settle.deg.toFixed(1)} 度`);
console.log('  接缝静止度(起手/收势，度):', report.seam.map((s) => `${s.word} ${s.in_deg}/${s.out_deg}`).join(' '));
console.log(`  语速系数：0.6× -> ${slow.total.toFixed(2)}s，1× -> ${plan.total.toFixed(2)}s，1.6× -> ${fast.total.toFixed(2)}s`);
console.log('非手部通道:');
for (const [type, entry] of Object.entries(expression)) {
  console.log(`  ${entry.label}: 峰值表情 ${entry.peak_expression[0]}=${entry.peak_expression[1]}，头 pitch ${entry.head_pitch_range}，yaw ${entry.head_yaw_range}`);
}
console.log('控制台报错:', errors.length ? errors.join(' | ') : '(none)');
console.log('结论:', report.passed ? '通过（M2 浏览器侧）' : `有问题：${problems.join('；')}`);
console.log('报告: docs/m2-report.json（截图 docs/m2-*.png）');

await browser.close();
if (server) server.kill();
process.exit(report.passed ? 0 : 1);
