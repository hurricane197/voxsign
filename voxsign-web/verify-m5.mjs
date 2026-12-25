/**
 * M5 的自动化验收（浏览器侧）。
 *
 * 验的是 TASKS.md 的 M5 四条**在网页上真的成立**：
 *
 *   5.1 双通道界面 —— 左数字人（画布真的铺在 #stage 里）、右字幕流；手动「打这句话」
 *       也进右栏字幕流；术语点查、语速滑杆、重播按钮都在；
 *   5.2 术语后台 —— 改一条术语 → 后端立刻记下、`docs/…约定表.md` **当场重写**；
 *       上传/替换动作片段（坏的片段要被打回）；一键重建索引；
 *   5.3 课前预生成 —— 讲稿批量出方案并写缓存；课中同一句话经**真 WebSocket** 打出来，
 *       `cached=true`、延迟里 gloss 与查表两段按 0 计（这两段是真没跑）；
 *   5.4 演示排练 —— 3 分钟脚本的台阶逐条有判据，**连跑 3 遍都过**（M5 的验收口径）。
 *
 * 一切采样都走 `window.__voxsign.*` 钩子，不靠 sleep（M1 立的规矩）：
 *   node verify-m5.mjs                                   # 自己起 vite + 后端
 *   node verify-m5.mjs --url http://localhost:5186 --ws ws://127.0.0.1:8020/ws/session
 */
import { chromium } from 'playwright';
import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';

const args = process.argv.slice(2);
const pick = (name, fallback) => {
  const index = args.indexOf(name);
  return index >= 0 ? args[index + 1] : fallback;
};
const VITE_PORT = Number(pick('--vite-port', '5186'));
const WS_PORT = Number(pick('--ws-port', '8020'));
const PYTHON = process.env.VOXSIGN_PYTHON || 'python';
const HERE = new URL('.', import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, '$1');
const PIPELINE = `${HERE}../pipeline`;

const urlArg = pick('--url', null);
const baseUrl = urlArg || `http://localhost:${VITE_PORT}/`;
const wsUrl = pick('--ws', `ws://127.0.0.1:${WS_PORT}/ws/session`);
const httpBase = wsUrl.replace(/^wss/, 'https').replace(/^ws/, 'http').replace(/\/ws\/session\/?$/, '');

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

async function stop(child) {
  if (!child || !child.pid) return;
  try {
    // shell: true 起的是 cmd.exe，kill 它只杀掉那层壳，vite 与后端会变成孤儿留在端口上，
    // 下一轮就跑在旧进程上（改了后端代码却像没生效，能查半天）。Windows 上整棵树一起收。
    if (process.platform === 'win32') {
      spawnSync('taskkill', ['/pid', String(child.pid), '/T', '/F'], { stdio: 'ignore' });
    } else {
      child.kill('SIGTERM');
    }
  } catch { /* 已经没了 */ }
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
  // 已经有后端在跑就直接用（本地手动起服务时不必再拉一个；也要避开受限环境下 spawn 被拒）
  if (await waitForUrl(`${httpBase}/health`, 1500)) return null;
  const child = spawn(PYTHON, ['server.py', '--asr', 'replay', '--port', String(WS_PORT)], {
    cwd: PIPELINE, shell: true, stdio: ['ignore', 'pipe', 'pipe'],
  });
  if (!(await waitForUrl(`${httpBase}/health`, 60000))) {
    child.kill();
    throw new Error(`python 后端起不来（${PYTHON} server.py；先 pip install fastapi uvicorn）`);
  }
  return child;
}

const vite = await ensureVite();
const backend = await ensureBackend();

fs.mkdirSync('docs', { recursive: true });

const browser = await chromium.launch({
  args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader'],
});
const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
// 自检里有一处**故意**传坏片段（要证明后端会打回），浏览器必然报一条 400。
// 它是"闸门生效"的证据、不是故障，所以按状态码放行并单独记数；
// 跑完再断言这条 400 确实出现过——否则"打回"这一步可能根本没打到后端。
let expectedErrors = 0;
page.on('console', (message) => {
  if (message.type() !== 'error') return;
  const text = message.text();
  if (/status of 400/.test(text)) {
    expectedErrors += 1;
    return;
  }
  errors.push(text);
});
page.on('pageerror', (error) => errors.push(`pageerror: ${error.message}`));

const query = `ws=${encodeURIComponent(wsUrl)}`;
await page.goto(`${baseUrl}${baseUrl.includes('?') ? '&' : '?'}${query}`, { waitUntil: 'load' });
// Playwright 的签名是 waitForFunction(fn, arg, options)：第二个位置是"给 fn 的参数"，不是选项。
// 写成 (fn, { timeout }) 时超时设置会被当成 arg 吞掉，实际还是默认的 30s——别在这上面吃了哑巴亏。
await page.waitForFunction(() => window.__voxsign?.state?.().ready === true, undefined, { timeout: 60000 });
await page.waitForFunction(() => Boolean(window.__voxsign?.m5), undefined, { timeout: 30000 });

const hook = (fn, arg) => page.evaluate(fn, arg);

// ================================================================ 5.1 双通道界面
const layout = await hook(() => window.__voxsign.m5.layout());
report.layout = layout;
if (!layout.canvasInStage) problems.push('数字人画布不在左侧舞台里（任务 5.1 要求左数字人）');
if (!layout.stageLeftOfPanel) problems.push(`字幕流没有在数字人右边：stage.x=${layout.stage.x} panel.x=${layout.panel?.x}`);
if (!layout.panel || layout.panel.w < 200) problems.push(`字幕流太窄：${JSON.stringify(layout.panel)}`);
if (layout.canvas.w < layout.stage.w * 0.9 || layout.canvas.h < layout.stage.h * 0.9) {
  problems.push(`画布没有铺满左侧舞台：canvas=${JSON.stringify(layout.canvas)} stage=${JSON.stringify(layout.stage)}`);
}
const controls = await hook(() => ({
  term: Boolean(document.getElementById('btn-term') && document.getElementById('term-query')),
  rate: Boolean(document.getElementById('rate')),
  replay: Boolean(document.getElementById('btn-replay')),
  feedback: Boolean(document.getElementById('btn-feedback')),
}));
report.controls = controls;
for (const [name, ok] of Object.entries(controls)) {
  if (!ok) problems.push(`任务 5.1 的控件缺了：${name}`);
}

// 手动「打这句话」也进右栏字幕流（双通道对同一句话）
await hook(() => window.__voxsign.m5.clearSubtitles());
const manual = await hook(() => window.__voxsign.m5.manual('今天 讲 函数 方程'));
const afterManual = await hook(() => ({
  dom: window.__voxsign.asr.dom().subtitles,
  stream: window.__voxsign.asr.subtitles(),
}));
report.manual = { plan: manual, dom: afterManual.dom, stream: afterManual.stream.map((s) => `${s.id}:${s.source}`) };
if (!manual || manual.words.length !== 4) problems.push(`手动打这句话没排上词：${JSON.stringify(manual)}`);
if (afterManual.dom !== 1) problems.push(`手动打的句子没进字幕流（DOM=${afterManual.dom}）`);
if (afterManual.stream[0]?.source !== 'manual') problems.push('手动那句在字幕流里没标成 manual');
if (afterManual.stream[0]?.display !== '今天 讲 函数 方程') problems.push(`手动那句的 display 不对：${afterManual.stream[0]?.display}`);
const replay = await hook(() => window.__voxsign.m5.replay());
report.replay = replay;
if (!replay || replay.text !== '今天 讲 函数 方程') problems.push(`重播没有播回上一句：${JSON.stringify(replay)}`);

const ratePlans = await hook(() => ({
  slow: window.__voxsign.plan(['今天', '讲', '函数'], { rate: 0.6 }).total,
  fast: window.__voxsign.plan(['今天', '讲', '函数'], { rate: 1.5 }).total,
}));
report.rate = ratePlans;
if (!(ratePlans.slow > ratePlans.fast)) problems.push(`语速滑杆没有影响时间线：${JSON.stringify(ratePlans)}`);

const known = await hook(() => window.__voxsign.m5.lookup('定理'));
const unknown = await hook(() => window.__voxsign.m5.lookup('量子隧穿'));
report.lookup = { known, unknown };
if (!known?.in_library) problems.push('术语点查：定理 应该在动作库里');
if (!known?.has_term) problems.push('术语点查：定理 应该有约定打法');
if (!known?.fingers) problems.push('术语点查：定理 应该带手指字母');
if (unknown?.in_library) problems.push('术语点查：量子隧穿 不该在动作库里');

// ================================================================ 5.2 术语后台
const adminState = await hook(() => window.__voxsign.m5.adminOpen());
report.admin_initial = { counts: adminState.counts, terms: adminState.terms.length };
if (!adminState.counts || adminState.counts.terms !== 20) problems.push(`术语后台没读到 20 条术语：${JSON.stringify(adminState.counts)}`);
if (adminState.terms.length !== 20) problems.push('术语后台表格行数不是 20');
const beforeFingers = adminState.terms.find((t) => t.word === '定理')?.fingers ?? null;

const fingersMark = 'D L X M5';
const afterSet = await hook((args2) => window.__voxsign.m5.adminSet(args2[0], args2[1], args2[2]),
  ['定理', fingersMark, '右手食指先点一下，再沿左掌心向右上划一条线（后台验收用）']);
const termAfter = afterSet.terms.find((t) => t.word === '定理');
report.admin_set = { term: termAfter, doc: afterSet.doc, last: afterSet.last };
if (termAfter?.source !== 'override') problems.push(`改完术语后来源不是 override：${JSON.stringify(termAfter)}`);
if (termAfter?.fingers !== fingersMark) problems.push(`改完术语后手指字母没生效：${termAfter?.fingers}`);
const doc = await hook(() => window.__voxsign.m5.adminDoc());
report.admin_doc = { path: doc.path, exists: doc.exists, has_fingers: doc.markdown.includes(fingersMark), has_tag: doc.markdown.includes('后台改') };
if (!doc.exists) problems.push(`约定表文件不存在：${doc.path}`);
if (!doc.markdown.includes(fingersMark)) problems.push('约定表没有立刻写上新打法（「改完立刻生效」没成立）');
if (!doc.markdown.includes('后台改')) problems.push('约定表没有标出这一行来自后台改动');

// 上传 / 替换动作片段：坏片段必须被打回
const clipText = await page.evaluate(async () => (await fetch('/motions/谢谢.json')).text());
const badClip = { ...JSON.parse(clipText), word: '我' };
const badResult = await hook(async (bad) => {
  try {
    await window.__voxsign.m5.uploadMotion('谢谢', bad);
    return { ok: true };
  } catch (err) {
    return { ok: false, detail: String(err.message) };
  }
}, badClip);
report.bad_upload = badResult;
if (badResult.ok) problems.push('word 不一致的坏片段居然被接受了');
if (!/不一致|word/.test(badResult.detail ?? '')) problems.push(`坏片段的报错没说清原因：${badResult.detail}`);

const goodUpload = await hook(async (clip) => {
  const info = await window.__voxsign.m5.uploadMotion('谢谢', clip);
  return { ok: true, replaced: info.replaced, duration: info.duration, clips: info.index.clips, missing: info.index.missing_clip };
}, JSON.parse(clipText));
report.good_upload = goodUpload;
// M6.3 之后动作库 = 80 个词 + 36 个手指字母段，所以这里只要求"词的底数还在"（M2 任务 2.1）
if (!goodUpload.ok || !(goodUpload.clips >= 80)) problems.push(`替换片段后索引里的片段数不对（应 ≥80）：${JSON.stringify(goodUpload)}`);

const rebuild = await hook(() => window.__voxsign.m5.adminRebuild());
report.rebuild = rebuild;
if (!(rebuild.clips >= 80)) problems.push(`重建索引后片段数不对（应 ≥80）：${rebuild.clips}`);
if (rebuild.missing_clip.length) problems.push(`有术语没有动作片段：${rebuild.missing_clip}`);

const afterReset = await hook(() => window.__voxsign.m5.adminReset('定理'));
const termReset = afterReset.terms.find((t) => t.word === '定理');
report.admin_reset = { term: termReset };
if (termReset?.source !== 'default') problems.push(`恢复默认后来源不是 default：${JSON.stringify(termReset)}`);
if (termReset?.fingers !== beforeFingers) problems.push(`恢复默认后打法没变回原样：${termReset?.fingers} vs ${beforeFingers}`);

// ================================================================ 5.3 课前预生成
const lessonText = '大家好。\n今天讲函数和方程。\n作业写在黑板上。\n这个定理我不懂。';
const pregenOpen = await hook(() => window.__voxsign.m5.pregenOpen());
report.pregen_open = pregenOpen.cache;
const pregenState = await hook((text) => window.__voxsign.m5.pregenRun(text), lessonText);
report.pregen = pregenState.last;
report.pregen_cache = pregenState.cache;
if (!pregenState.last || pregenState.last.sentences !== 4) problems.push(`预生成没出 4 句：${JSON.stringify(pregenState.last)}`);
if (!pregenState.cache || pregenState.cache.entries < 4) problems.push(`课前缓存没写进去：${JSON.stringify(pregenState.cache)}`);
for (const key of ['大家好', '今天讲函数和方程', '作业写在黑板上', '这个定理我不懂']) {
  if (!pregenState.last?.keys?.includes(key)) problems.push(`缓存的键少了「${key}」：${JSON.stringify(pregenState.last?.keys)}`);
}

// 课中命中：同一句话经真 WebSocket 打出来，cached=true，gloss/查表两段按 0 计
await hook(() => window.__voxsign.m5.clearSubtitles());
const cacheUtterance = {
  id: 'C1',
  zh: '今天讲函数和方程。',
  expected_gloss: ['今天', '讲', '函数', '方程'],
  expected_marks: [],
  expected_spatial: {},
  expected_fingerspell: [],
  asr: {
    final: '今天讲函数和方程', confidence: 0.95, speech_ms: 1600, asr_latency_ms: 300, tail_ms: 300,
    partials: [{ at_ms: 700, text: '今天讲' }, { at_ms: 1300, text: '今天讲函数和方程' }],
  },
};
await hook((rows) => window.__voxsign.asr.script(rows), [cacheUtterance]);
// 字幕的 id 是后端按"第几句"自己编的（U1、U2…），不是脚本里写的那个 id——按 id 取一定取不到。
// 所以按"这句话 + 缓存标记"取（M5 第一版就栽在按 id 取上）。
await page.waitForFunction(
  () => window.__voxsign.asr.subtitles().some((s) => s.text === '今天讲函数和方程' && s.cached === true),
  undefined,
  { timeout: 60000 },
);
const cachedState = await hook(() => ({
  subtitles: window.__voxsign.asr.subtitles(),
  latency: window.__voxsign.asr.latency(),
  played: window.__voxsign.asr.played(),
}));
const cachedFinal = cachedState.subtitles.find((s) => s.text === '今天讲函数和方程');
report.cache_hit = {
  mode: cachedFinal?.mode, cached: cachedFinal?.cached, source: cachedFinal?.source,
  display: cachedFinal?.display, latency: cachedState.latency,
};
if (!cachedFinal) problems.push('课前缓存命中那句没有出 final');
if (cachedFinal?.cached !== true) problems.push(`课中命中缓存没标出来：cached=${cachedFinal?.cached}`);
if (cachedFinal?.source !== 'cache') problems.push(`命中缓存的 final 的 source 不是 cache：${cachedFinal?.source}`);
if (cachedFinal?.mode !== 'sign') problems.push(`缓存命中的句子没有打手语：mode=${cachedFinal?.mode}`);
if (JSON.stringify(cachedFinal?.gloss) !== JSON.stringify(['今天', '讲', '函数', '方程'])) {
  problems.push(`缓存命中的 gloss 不对：${JSON.stringify(cachedFinal?.gloss)}`);
}
const latency = cachedState.latency;
if (!latency) problems.push('缓存命中那句没有 latency 消息');
if ((latency?.gloss_ms ?? 1) !== 0) problems.push(`命中缓存时 gloss 那一段应该真的没跑（gloss_ms=${latency?.gloss_ms}）`);
if ((latency?.lookup_ms ?? 1) !== 0) problems.push(`命中缓存时查表那一段应该真的没跑（lookup_ms=${latency?.lookup_ms}）`);
if (!(latency?.notes ?? []).some((note) => note.includes('缓存'))) {
  problems.push(`latency 没说明「命中课前缓存」：${JSON.stringify(latency?.notes)}`);
}
if (!latency?.within_budget) problems.push('命中缓存的句子居然超出预算');

// 对照：没预生成的句子必须真跑 gloss 与查表（不能整条路都被缓存糊掉）
const missUtterance = {
  id: 'C2', zh: '我们一起学习。', expected_gloss: ['我们', '一起', '学习'],
  expected_marks: [], expected_spatial: {}, expected_fingerspell: [],
  asr: {
    final: '我们一起学习', confidence: 0.95, speech_ms: 1500, asr_latency_ms: 300, tail_ms: 300,
    partials: [{ at_ms: 900, text: '我们一起学习' }],
  },
};
await hook((rows) => window.__voxsign.asr.script(rows), [missUtterance]);
await page.waitForFunction(
  () => window.__voxsign.asr.subtitles().some((s) => s.text === '我们一起学习'),
  undefined,
  { timeout: 60000 },
);
const missState = await hook(() => ({
  final: window.__voxsign.asr.subtitles().find((s) => s.text === '我们一起学习'),
  latency: window.__voxsign.asr.latency(),
}));
report.cache_miss = { mode: missState.final?.mode, cached: missState.final?.cached, source: missState.final?.source };
if (missState.final?.cached) problems.push('没预生成的句子居然也标了缓存');
if (missState.final?.source !== 'realtime') problems.push(`未命中缓存的句子 source 不是 realtime：${missState.final?.source}`);

// ================================================================ 5.4 演示排练（连跑 3 遍）
const script = await hook(() => window.__voxsign.m5.demoOpen());
report.demo_script = script;
if (!script || script.steps.length !== 5) problems.push(`演示脚本不是 5 步：${script?.steps?.length}`);
for (const step of script?.steps ?? []) {
  if (step.kind === 'admin') continue;
  if (!step.display) problems.push(`演示第 ${step.id} 步没有 display（后端没算出来）`);
  if (step.missing?.length) problems.push(`演示第 ${step.id} 步有动作库没有的词：${step.missing}`);
}
const runs = [];
for (let i = 1; i <= 3; i += 1) {
  const run = await hook(() => window.__voxsign.m5.demoRun({ fast: true }));
  runs.push({ passed: run.passed, durationMs: run.durationMs, steps: run.steps.map((s) => `${s.id}${s.ok ? 'ok' : 'FAIL'}`) });
  if (!run.passed) {
    problems.push(`演示第 ${i} 遍没通过：${run.steps.filter((s) => !s.ok).map((s) => `${s.id} ${s.detail}`).join('；')}`);
  }
}
const demoState = await hook(() => window.__voxsign.m5.demo());
report.demo_runs = { runs, consecutive: demoState.consecutive };
if (demoState.consecutive < 3) problems.push(`演示脚本没有连绿 3 遍（consecutive=${demoState.consecutive}）`);
const docAfterDemo = await hook(() => window.__voxsign.m5.adminDoc());
report.demo_doc = { has_tag: docAfterDemo.markdown.includes('后台改') };
if (!docAfterDemo.markdown.includes('后台改')) problems.push('演示改词后约定表没有立刻更新');
await hook(() => window.__voxsign.m5.adminReset('定理'));   // 收场：别把仓库里的约定表留成改过的

// 「看不懂」反馈标记（任务 5.4 第 4 步）
await hook(() => window.__voxsign.m5.clearSubtitles());
await hook(() => window.__voxsign.m5.manual('老师 今天 上课'));
const flagged = await hook(() => window.__voxsign.m5.feedback('老师 今天 上课'));
const flagState = await hook(() => ({
  log: window.__voxsign.m5.feedbackLog(),
  dom: document.querySelectorAll('#asr-subtitles li[data-flag="1"]').length,
}));
report.feedback = { flagged, log: flagState.log, dom: flagState.dom };
if (!flagged) problems.push('「看不懂」反馈没记上');
if (flagState.log.length !== 1) problems.push(`反馈日志不是 1 条：${flagState.log.length}`);
if (flagState.dom !== 1) problems.push(`页面上没标出「看不懂」：dom=${flagState.dom}`);

await page.screenshot({ path: 'docs/m5-ui.png' });
await hook(() => window.__voxsign.m5.adminOpen());
await page.screenshot({ path: 'docs/m5-admin.png' });

if (expectedErrors < 1) problems.push('没看到故意触发的 400——坏片段那一步没真的被后端打回');
report.expected_errors = expectedErrors;
report.problems = problems;
report.passed = problems.length === 0 && errors.length === 0;
fs.writeFileSync('docs/m5-report.json', JSON.stringify(report, null, 2));

console.log(`布局：画布在舞台内=${layout.canvasInStage}，左舞台 x=${layout.stage.x} < 字幕流 x=${layout.panel?.x}`);
console.log(`术语后台：${adminState.counts.terms} 条术语 / 改完立刻生效=${report.admin_doc.has_fingers} / 坏片段被打回=${!report.bad_upload.ok}`);
console.log(`课前预生成：缓存 ${report.pregen_cache?.entries} 句；课中命中缓存=${report.cache_hit?.cached}（gloss_ms=${report.cache_hit?.latency?.gloss_ms}）`);
console.log(`演示排练：连绿 ${report.demo_runs?.consecutive} 遍（本遍 ${report.demo_runs?.runs?.[0]?.passed}）`);
console.log('控制台报错:', errors.length ? errors.join(' | ') : '(none)');
console.log('结论:', report.passed ? '通过（M5 浏览器侧）' : `有问题：${problems.join('；')}`);
console.log('报告: docs/m5-report.json（截图 docs/m5-ui.png / docs/m5-admin.png）');

await browser.close();
await stop(vite);
await stop(backend);
process.exit(report.passed ? 0 : 1);
