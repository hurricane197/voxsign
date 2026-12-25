/**
 * M4 的自动化验收（浏览器侧）。
 *
 * 验的是 TASKS.md 的 M4 交付**在网页上**真的成立：
 *
 *   4.2 端到端 —— 网页真连后端（真 WebSocket），推完 10 句的音频帧之后：
 *        字幕流 10 条、数字人排队打了 9 句、只字幕 1 句（置信度 0.55 那句）；
 *   4.3 三招 —— ①低置信度只上字幕（字幕不丢、不排播放队）；
 *        ②中间结果预取（预取的词全在动作库，且真的把时间线搭好了）；
 *        ③延迟分开计并在预算内（页面上那行数字就是 ASR/gloss/查表/渲染）。
 *
 * 两条独立的路：
 *   A) **事件注入**：手工喂 ready/partial/prefetch/final/latency/degraded，
 *      验界面自己的三条分支（打手语 / 只字幕 / 降级）——不需要后端，永远能跑；
 *   B) **真后端**：自己起 uvicorn（`python pipeline/server.py --asr replay`）和 vite，
 *      网页真连 `ws://…/ws/session`，稿子从后端 `/api/script` 拿
 *      （"前后端用同一份稿子"这件事也顺带验了）。
 *
 * 一切采样都走界面暴露的钩子（`window.__voxsign.asr.*`），不靠 sleep：
 * 页面卡不卡都不影响结论——这是 M1 立的规矩。
 *
 * 用法：
 *   node verify-m4.mjs                                   # 自己起 vite + 后端
 *   node verify-m4.mjs --url http://localhost:5185 --ws ws://127.0.0.1:8019/ws/session
 *   node verify-m4.mjs --skip-server                     # 只跑 A
 */
import { chromium } from 'playwright';
import { spawn } from 'node:child_process';
import fs from 'node:fs';

const args = process.argv.slice(2);
const pick = (name, fallback) => {
  const index = args.indexOf(name);
  return index >= 0 ? args[index + 1] : fallback;
};
const VITE_PORT = Number(pick('--vite-port', '5185'));
const WS_PORT = Number(pick('--ws-port', '8019'));
const skipServer = args.includes('--skip-server');
const PYTHON = process.env.VOXSIGN_PYTHON || 'python';
const HERE = new URL('.', import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, '$1');
const PIPELINE = `${HERE}../pipeline`;

const urlArg = pick('--url', null);
const baseUrl = urlArg || `http://localhost:${VITE_PORT}/`;
const wsUrl = pick('--ws', `ws://127.0.0.1:${WS_PORT}/ws/session`);

const problems = [];
const errors = [];
const report = { generated_at: new Date().toISOString(), base: baseUrl, ws: wsUrl, problems, errors, passed: true };

async function waitForUrl(url, timeoutMs) {
  const started = Date.now();
  while (Date.now() - started < timeoutMs) {
    try {
      const response = await fetch(url);
      if (response.ok) return true;
    } catch {
      /* 还没起来 */
    }
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
  return false;
}

async function ensureVite() {
  if (urlArg) return null;
  const child = spawn('npm', ['run', 'dev', '--', '--port', String(VITE_PORT), '--strictPort'], {
    cwd: HERE, shell: true, stdio: ['ignore', 'pipe', 'pipe'],
  });
  if (!(await waitForUrl(baseUrl, 60000))) {
    child.kill();
    throw new Error('vite dev 起不来（60s 超时）');
  }
  return child;
}

async function ensureBackend() {
  if (skipServer) return null;
  // 已经有后端在跑就直接用（本地手动起服务时不必再拉一个；也要避开受限环境下 spawn 被拒）
  if (await waitForUrl(`http://127.0.0.1:${WS_PORT}/health`, 1500)) return null;
  const child = spawn(PYTHON, ['server.py', '--asr', 'replay', '--port', String(WS_PORT)], {
    cwd: PIPELINE, shell: true, stdio: ['ignore', 'pipe', 'pipe'],
  });
  if (!(await waitForUrl(`http://127.0.0.1:${WS_PORT}/health`, 60000))) {
    child.kill();
    throw new Error(`python 后端起不来（${PYTHON} server.py；先 pip install fastapi uvicorn）`);
  }
  return child;
}

const vite = await ensureVite();
let backend = null;
if (!skipServer) backend = await ensureBackend();

fs.mkdirSync('docs', { recursive: true });

const browser = await chromium.launch({
  args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader'],
});
const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
page.on('console', (message) => {
  if (message.type() === 'error') errors.push(message.text());
});
page.on('pageerror', (error) => errors.push(`pageerror: ${error.message}`));

const asrHook = (fn, arg) => page.evaluate(fn, arg);
const snapshot = () => page.evaluate(() => ({
  subtitles: window.__voxsign.asr.subtitles(),
  queued: window.__voxsign.asr.queued(),
  played: window.__voxsign.asr.played(),
  prefetch: window.__voxsign.asr.prefetch(),
  latency: window.__voxsign.asr.latency(),
  state: window.__voxsign.asr.state(),
  dom: window.__voxsign.asr.dom(),
  sequence: window.__voxsign.sequenceState(),
  library: window.__voxsign.state().words,
}));

async function loadPage() {
  await page.goto(`${baseUrl}${baseUrl.includes('?') ? '&' : '?'}ws=${encodeURIComponent(wsUrl)}`, { waitUntil: 'load' });
  await page.waitForFunction(() => window.__voxsign?.state?.().ready === true, { timeout: 60000 });
  await page.waitForFunction(() => Boolean(window.__voxsign?.asr), { timeout: 30000 });
}

// ================================================================ A) 事件注入（不需要后端）
await loadPage();

const LATENCY = { type: 'latency', id: 'T1', asr_ms: 320, gloss_ms: 0.4, lookup_ms: 0.02,
  render_ms: 200, total_ms: 520.42, within_budget: true, notes: [],
  budget: { asr_ms: 400, gloss_ms: 300, lookup_ms: 50, render_ms: 200, total_ms: 2000 } };
const SIGN_FINAL = {
  type: 'final', id: 'T1', text: '老师今天上课讲什么', confidence: 0.95, confidence_source: 'asr',
  mode: 'sign', reason: null, gloss: ['老师', '今天', '上课', '讲', '什么'],
  display: '老师 今天 上课 讲 [疑问] 什么', non_manual: [{ index: 4, type: 'question' }],
  spatial: { 老师: '左上' }, fingerspell: [], not_in_library: [], dropped: [], engine: 'rules',
  queue: [{ word: '老师', clip: 'motions/老师.json', duration: 1.4 }], missing: [], t_ms: 2220,
};
const LOW_FINAL = {
  type: 'final', id: 'T2', text: '今天讲概率和几何', confidence: 0.55, confidence_source: 'asr',
  mode: 'subtitle_only', reason: 'low_confidence(0.55)', gloss: ['今天', '讲', '概率'],
  display: '今天 讲 概率', non_manual: [], spatial: {}, fingerspell: [],
  not_in_library: ['几何'], dropped: [], engine: 'rules', queue: [], missing: [], t_ms: 2140,
};
const DEGRADED = { type: 'degraded', id: 'T3', reason: 'asr_timeout',
  detail: '说完话 3200ms 还没出 final（上限 3000ms）', text: '老师今天', mode: 'subtitle_only' };

await asrHook((m) => window.__voxsign.asr.event(m), {
  type: 'ready', engine: 'replay', placeholder: true, hotword_count: 20, motion_words: 80,
  confidence_threshold: 0.6, asr_timeout_ms: 3000, sample_rate: 16000, frame_ms: 100,
  budget: { asr_ms: 400, gloss_ms: 300, lookup_ms: 50, render_ms: 200, total_ms: 2000 },
});
// ready 之后立刻看状态栏：这里该有"占位识别"的角标（没装 funasr / 没接麦克风也能跑通链路）
const readyState = (await snapshot()).dom.state;
report.injected = { ready_state: readyState };
if (!/占位识别/.test(readyState)) problems.push(`ready 消息没有把"占位识别"标出来：${readyState}`);

await asrHook((m) => window.__voxsign.asr.event(m), { type: 'partial', id: 'T1', text: '老师今天', t_ms: 1200, index: 1 });
await asrHook((m) => window.__voxsign.asr.event(m), { type: 'prefetch', id: 'T1', text: '老师今天',
  words: ['老师', '今天'], hits: ['老师', '今天'], missing: [], at_ms: 1200, took_ms: 0.2 });
await asrHook((m) => window.__voxsign.asr.event(m), SIGN_FINAL);
await asrHook((m) => window.__voxsign.asr.event(m), LATENCY);

let state = await snapshot();
const t1 = state.subtitles.find((item) => item.id === 'T1');
Object.assign(report.injected, { subtitles: state.dom.subtitles, queued: state.queued.length,
  played: state.played.length, latency_text: state.dom.latency, state_text: state.dom.state });
if (!t1 || t1.mode !== 'sign') problems.push('注入的"打手语"那句没有进字幕流');
// 队列可能在两次采样之间就被渲染循环取走了，所以"排队 + 已播"两条加起来算
if (state.queued.length + state.played.length !== 1) {
  problems.push(`注入的"打手语"那句没有排队/播放（queue=${state.queued.length} played=${state.played.length}）`);
}
if (!/520|521/.test(state.dom.latency)) problems.push(`延迟那一行没显示出来：${state.dom.latency}`);
if (state.prefetch.count !== 1 || state.prefetch.prefetched === null) {
  problems.push('预取消息没有触发时间线预搭（player.prefetched 为空）');
}

const flushed = await asrHook(() => window.__voxsign.asr.flush());
state = await snapshot();
report.injected.flushed = flushed;
report.injected.played = state.played.length;
report.injected.sequence = state.sequence ? { words: state.sequence.words, total: state.sequence.total } : null;
if (state.played.length !== 1 || state.queued.length !== 0) {
  problems.push(`排队播放没有把句子播出去（played=${state.played.length} / queue=${state.queued.length}）`);
}
if (!state.sequence || !state.sequence.words?.length) {
  problems.push('播放之后时间线上一个词都没有（界面没真打）');
}

const playedAfterSign = state.played.length;
await asrHook((m) => window.__voxsign.asr.event(m), LOW_FINAL);
state = await snapshot();
report.injected.subtitle_only = { dom: state.dom.subtitleOnly, state_text: state.dom.state,
  queued: state.queued.length, played: state.played.length };
if (state.dom.subtitleOnly !== 1) problems.push(`低置信度那句没有标成"只字幕"（dom=${state.dom.subtitleOnly}）`);
if (state.queued.length !== 0) problems.push('低置信度那句居然排进了播放队（会打错手语）');
if (state.played.length !== playedAfterSign) problems.push(`低置信度那句被播了（played=${state.played.length}）`);
if (!/只上字幕/.test(state.dom.state)) problems.push(`状态栏没说清"只上字幕"：${state.dom.state}`);

await asrHook((m) => window.__voxsign.asr.event(m), DEGRADED);
state = await snapshot();
report.injected.degraded_text = state.dom.state;
if (!/降级/.test(state.dom.state)) problems.push(`超时降级没有提示：${state.dom.state}`);

// ================================================================ B) 真后端（WebSocket 往返）
if (skipServer) {
  report.backend = { skipped: '--skip-server' };
} else {
  await page.reload({ waitUntil: 'load' });
  await page.waitForFunction(() => window.__voxsign?.state?.().ready === true, { timeout: 60000 });

  const connected = await asrHook(() => window.__voxsign.asr.connect());
  if (!connected) problems.push('网页连不上后端（ws://…/ws/session）');
  const ready = (await snapshot()).state.ready;
  report.backend = { ready };
  if (!ready || ready.engine !== 'replay' || !ready.placeholder) problems.push(`后端 ready 不对：${JSON.stringify(ready)}`);
  // M6.3 之后动作库 = 80 个词 + 36 个手指字母段；这里的口径是"词的底数还在"（M2 任务 2.1）
  if (!ready || !(ready.motion_words >= 80)) problems.push(`后端查到的动作库只有 ${ready?.motion_words} 个片段（M2 要求 ≥80 个词）`);
  if (!ready || (ready.hotwords ?? []).length !== 20) problems.push(`后端热词不是 20 个：${ready?.hotwords?.length}`);

  const frames = await asrHook(() => window.__voxsign.asr.script());
  report.backend.frames = frames;
  if (!(frames > 50)) problems.push(`音频帧太少（${frames}）：脚本模式没推起来`);

  await page.waitForFunction(() => window.__voxsign.asr.subtitles().filter((s) => /^U\d+$/.test(s.id)).length >= 10,
    { timeout: 60000 });
  state = await snapshot();
  const stream = state.subtitles.filter((item) => /^U\d+$/.test(item.id));
  const signed = stream.filter((item) => item.mode === 'sign');
  const subtitled = stream.filter((item) => item.mode !== 'sign');
  report.backend.stream = {
    count: stream.length,
    signed: signed.length,
    subtitle_only: subtitled.map((item) => ({ id: item.id, reason: item.reason, confidence: item.confidence })),
    display: signed.map((item) => `${item.id} ${item.display}`),
    state_text: state.dom.state,
  };
  if (stream.length !== 10) problems.push(`字幕流只有 ${stream.length} 条，期望 10`);
  if (signed.length !== 9) problems.push(`打了 ${signed.length} 句，期望 9`);
  if (subtitled.length !== 1 || !String(subtitled[0]?.reason ?? '').startsWith('low_confidence')) {
    problems.push(`"只字幕"的分支不对：${JSON.stringify(subtitled)}`);
  }
  for (const item of signed) {
    if (!item.gloss?.length) problems.push(`${item.id} 打了手语却没有 gloss`);
    if (item.missing?.length) problems.push(`${item.id} 有动作库没有的词：${item.missing}`);
  }
  if (state.prefetch.count < 10) problems.push(`预取只发生 ${state.prefetch.count} 次`);
  const outside = (state.prefetch.hits ?? []).filter((word) => !state.library.includes(word));
  if (outside.length) problems.push(`预取里混进了动作库没有的词：${outside}`);
  if (!state.prefetch.prefetched || !(state.prefetch.prefetched.segments > 0)) {
    problems.push('预取没有真的搭出时间线');
  }
  if (!state.latency || !state.latency.within_budget) problems.push(`延迟超出预算：${JSON.stringify(state.latency)}`);
  if ((state.latency?.total_ms ?? 9999) > 2000) problems.push(`端到端延迟 ${state.latency?.total_ms}ms 超过 2s`);
  if (!/ASR/.test(state.dom.latency ?? '')) problems.push('页面上没有显示分项延迟');
  if (state.dom.subtitles < 10) problems.push(`字幕 DOM 只有 ${state.dom.subtitles} 条`);

  report.backend.before_flush = { queued: state.queued.length, played: state.played.length };
  if (state.queued.length + state.played.length !== 9) {
    problems.push(`排队数不对：queue=${state.queued.length} + played=${state.played.length} != 9`);
  }

  const flushedCount = await asrHook(() => window.__voxsign.asr.flush());
  state = await snapshot();
  report.backend.after_flush = { flushed: flushedCount, queued: state.queued.length, played: state.played.length,
    playedIds: state.played.filter((item) => /^U\d+$/.test(item.id)).map((item) => item.id) };
  if (state.queued.length !== 0) problems.push('flush 之后队列没清空');
  if (state.played.filter((item) => /^U\d+$/.test(item.id)).length !== 9) {
    problems.push(`真的播出去的不是 9 句：${state.played.length}`);
  }
  if ((state.state.frames ?? 0) < 100) problems.push(`推给后端的帧数是 ${state.state.frames}，看着不像真发了`);

  await page.screenshot({ path: 'docs/m4-subtitles.png' });
}

report.problems = problems;
report.passed = problems.length === 0 && errors.length === 0;
fs.writeFileSync('docs/m4-report.json', JSON.stringify(report, null, 2));

console.log(`事件注入：字幕 ${report.injected.subtitles} 条 / 排队 ${report.injected.queued} / 播了 ${report.injected.played}`);
console.log(`  延迟行：${report.injected.latency_text}`);
console.log(`  只字幕那句：dom=${report.injected.subtitle_only.dom} / 状态：${report.injected.subtitle_only.state_text}`);
if (report.backend?.stream) {
  console.log(`真后端：字幕 ${report.backend.stream.count} 条（打 ${report.backend.stream.signed} / 只字幕 ${report.backend.stream.subtitle_only.length}）`);
  console.log(`  帧数 ${report.backend.frames} / 预取 ${report.backend.before_flush ? 'ok' : '—'} / ` +
    `flush 后播了 ${report.backend.after_flush.played} 句`);
}
console.log('控制台报错:', errors.length ? errors.join(' | ') : '(none)');
console.log('结论:', report.passed ? '通过（M4 浏览器侧）' : `有问题：${problems.join('；')}`);
console.log('报告: docs/m4-report.json（截图 docs/m4-subtitles.png）');

await browser.close();
if (vite) vite.kill();
if (backend) backend.kill();
process.exit(report.passed ? 0 : 1);
