/**
 * M5：手势的"基本演示"——一条命令出图、出 GIF、出报告。
 *
 *   cd voxsign-web && node demo-hand.mjs
 *
 * 产出（都落在 docs/）：
 *   hand-demo.png        手部特写下的一帧（"我"打到最饱满的那一刻）
 *   hand-demo-sheet.png  11 个手写词的**保持时刻**对照表（每个词一张，看手型对不对）
 *   hand-demo-hands.png  同一个对照表，但裁到"只看手"的放大版（手指怎么弯的一目了然）
 *   hand-demo.gif        一句话的连续二十几帧（看动作连不连贯、抽不抽）
 *   hand-demo-report.json 浏览器里**实际渲染出来的骨骼**逐帧速度/抖动/转轴反向
 *
 * 为什么要从浏览器里量一遍：pipeline 的验收量的是片段数据（录像空间里的合成世界速度），
 * 这里量的是 three.js 混合之后真正写到骨骼上的世界姿态。两者会不一样——播放端要把每根骨骼
 * 的局部差值共轭到数字人自己的静止坐标系，T-pose 的手臂和录像里的自然站姿不同向，
 * 于是录像空间里互相抵消的两段旋转（前臂向前 + 手腕后收）到模型上可能同向叠加。
 * M5 实测：录像空间合成 16 度/帧的片段，浏览器里手指世界速度到了 30-37 度/帧。
 * pipeline 侧因此加了「链式上界」限速（motion_filter.chain_speed_upper），这里复量一遍闭环。
 *
 * 采样必须**在一个 evaluate 里一次跑完**：Playwright 每次往返要 200ms 以上，跨 evaluate
 * 采样时 rAF 会推着时间线往前跑，加上 LoopOnce 的钳制，量出来的速度是假的（曾报 1255 度/帧）。
 * 现在采样期间还会 pauseLoop(true) 把渲染循环冻住。
 *
 * 和 verify-m*.mjs 同一套路：靠 window.__voxsign 钩子驱动，不靠 sleep 猜状态；
 * 自己起 vite + 后端（已经在跑就直接用），端口 5193/8025，不和验收脚本抢。
 */
import { chromium } from 'playwright';
import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';

const VITE_PORT = Number(process.env.DEMO_VITE_PORT || 5193);
const WS_PORT = Number(process.env.DEMO_WS_PORT || 8025);
const PYTHON = process.env.VOXSIGN_PYTHON || 'python';
const HERE = new URL('.', import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, '$1');
const PIPELINE = `${HERE}../pipeline`;
const BASE = `http://localhost:${VITE_PORT}/`;
const WS = `ws://127.0.0.1:${WS_PORT}/ws/session`;
const HTTP = `http://127.0.0.1:${WS_PORT}`;
const OUT = `${HERE}docs`;
const MOTIONS = `${HERE}public/motions`;
// 临时帧目录带上进程号：两个 demo 同时在跑时不会互相删对方的帧
const FRAMES = `${OUT}/hand-frames-${process.pid}`;
const SHEET_FRAMES = `${OUT}/hand-sheet-frames-${process.pid}`;

const SENTENCE = (process.env.HAND_DEMO_SENTENCE || '老师 问题 不懂').split(/\s+/).filter(Boolean);
const GIF_RATE = Number(process.env.HAND_DEMO_RATE || 1.3);
const GIF_FRAMES = Number(process.env.HAND_DEMO_FRAMES || 24);
const SAMPLE_STEP = 1 / 60;                 // 采样步长（秒）：比 30fps 细一倍，不漏峰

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

async function stop(child) {
  if (!child || !child.pid) return;
  try {
    if (process.platform === 'win32') spawnSync('taskkill', ['/pid', String(child.pid), '/T', '/F'], { stdio: 'ignore' });
    else child.kill('SIGTERM');
  } catch { /* 已经没了 */ }
}

async function ensureVite() {
  if (await waitForUrl(BASE, 1200)) return null;
  const child = spawn('npm', ['run', 'dev', '--', '--port', String(VITE_PORT), '--strictPort'], {
    cwd: HERE, shell: true, stdio: 'ignore',
  });
  if (!(await waitForUrl(BASE, 60000))) { await stop(child); throw new Error('vite 起不来'); }
  return child;
}

async function ensureBackend() {
  if (await waitForUrl(`${HTTP}/health`, 1500)) return null;
  const child = spawn(PYTHON, ['server.py', '--asr', 'replay', '--port', String(WS_PORT)], {
    cwd: PIPELINE, shell: true, stdio: 'ignore',
  });
  if (!(await waitForUrl(`${HTTP}/health`, 60000))) { await stop(child); throw new Error('后端起不来'); }
  return child;
}

/** 拼对照表 / GIF（PIL）。没装 PIL 就跳过，截图不受影响。 */
function pil(script, ...args) {
  const result = spawnSync(PYTHON, ['-c', script, ...args], { encoding: 'utf-8' });
  if (result.stdout) process.stdout.write(result.stdout);
  if (result.status !== 0) console.log('（PIL 没跑成，跳过拼图：' + (result.stderr || '').trim().split('\n').pop() + '）');
}

const SHEET_SCRIPT = `
import sys, glob, os
from PIL import Image, ImageDraw, ImageFont
frames = sorted(glob.glob(os.path.join(sys.argv[1], "*.png")))
if not frames: sys.exit("没有帧")
words = [os.path.splitext(os.path.basename(f))[0].split("-", 1)[1] for f in frames]
ims = [Image.open(f).convert("RGB") for f in frames]
if len(sys.argv) > 3:
    fw, fh = [float(v) for v in sys.argv[3].split(",")]
    ims = [i.crop((0, 0, int(i.width * fw), int(i.height * fh))) for i in ims]
w = min(i.width for i in ims); h = min(i.height for i in ims)
scale = min(1.0, 460 / w)
size = (int(w * scale), int(h * scale))
ims = [i.resize(size) for i in ims]
cols = 4
rows = (len(ims) + cols - 1) // cols
pad, cap = 8, 30
sheet = Image.new("RGB", (cols * size[0] + pad * (cols + 1), rows * (size[1] + cap) + pad * (rows + 1)), (20, 22, 26))
draw = ImageDraw.Draw(sheet)
font = None
for path in ("C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/simhei.ttf"):
    try:
        font = ImageFont.truetype(path, 22); break
    except Exception: pass
for i, (im, word) in enumerate(zip(ims, words)):
    r, c = divmod(i, cols)
    x = pad + c * (size[0] + pad)
    y = pad + r * (size[1] + cap + pad)
    sheet.paste(im, (x, y))
    draw.text((x + 4, y + size[1] + 3), word, fill=(230, 232, 236), font=font)
sheet.save(sys.argv[2])
print("sheet:", sys.argv[2], len(ims), "个词", sheet.size)
`;

const GIF_SCRIPT = `
import sys, glob
from PIL import Image
frames = sorted(glob.glob(sys.argv[1] + "/*.png"))
if not frames: sys.exit("没有帧")
ims = [Image.open(f).convert("RGB") for f in frames]
w, h = ims[0].size
scale = min(1.0, 560 / w)
ims = [i.resize((int(w * scale), int(h * scale))) for i in ims]
delay = int(sys.argv[3]) if len(sys.argv) > 3 else 120
ims[0].save(sys.argv[2], save_all=True, append_images=ims[1:], duration=delay, loop=0, optimize=True)
print("gif:", sys.argv[2], len(ims), "帧", ims[0].size)
`;

/** 逐帧定格采样（一个 evaluate 跑完，期间冻住 rAF）：量"浏览器里真正渲染出来的"世界速度。 */
const SAMPLE_SCRIPT = ({ bones, step }) => {
  const total = window.__voxsign.hand.state().total;
  window.__voxsign.pauseLoop(true);
  const Q = (a, b) => {
    const d = Math.min(1, Math.abs(a[0] * b[0] + a[1] * b[1] + a[2] * b[2] + a[3] * b[3]));
    return (2 * Math.acos(d) * 180) / Math.PI;
  };
  // 骨骼方向 = 世界四元数作用在骨骼自己的 +Y 上（VRM 骨骼沿 +Y）。
  // "来回抖"用**方向向量**的转轴反向来判，和 pipeline/verify_gestures.py 同一口径：
  // 四元数在极小角度上轴是噪声，方向向量的叉积稳定得多。
  const boneDir = (q) => {
    const [x, y, z, w] = q;
    return [2 * (x * y - w * z), 1 - 2 * (x * x + z * z), 2 * (y * z + w * x)];
  };
  const count = Math.max(2, Math.round(total / step));
  const samples = [];
  for (let i = 0; i <= count; i += 1) samples.push(window.__voxsign.hand.sample((total * i) / count));
  window.__voxsign.pauseLoop(false);

  const framesPerStep = step * 30;              // 一个采样步 = 几帧（30fps）
  const localMax = {};
  const worldMax = {};
  const jerkMax = {};
  const prevSpeed = {};
  const prevAxis = {};
  const prevDir = {};
  const series = [];
  let reversals = 0;
  let holds = 0;
  let worstJerk = { deg: 0, bone: null, t: 0 };
  for (let i = 1; i < samples.length; i += 1) {
    let worstDeg = 0;
    let worstBone = null;
    for (const bone of bones) {
      const a = samples[i - 1].bones[bone];
      const c = samples[i].bones[bone];
      if (!a || !c) continue;
      const dl = Q(a.local, c.local) / framesPerStep;
      if (Number.isFinite(dl) && dl > (localMax[bone] ?? 0)) localMax[bone] = dl;
      const dw = Q(a.world, c.world) / framesPerStep;
      if (!Number.isFinite(dw)) continue;
      if (dw > (worldMax[bone] ?? 0)) worldMax[bone] = dw;
      const jerk = Math.abs(dw - (prevSpeed[bone] ?? dw)) / framesPerStep;
      if (jerk > (jerkMax[bone] ?? 0)) jerkMax[bone] = jerk;
      if (jerk > worstJerk.deg) worstJerk = { deg: jerk, bone, t: samples[i].time };
      // 转轴反向：相邻两步的转轴夹角 > 90 度 = 手在"来回抖"，不是在做动作
      const dir = boneDir(c.world);
      if (prevDir[bone] && dw > 6) {
        const axis = [
          prevDir[bone][1] * dir[2] - prevDir[bone][2] * dir[1],
          prevDir[bone][2] * dir[0] - prevDir[bone][0] * dir[2],
          prevDir[bone][0] * dir[1] - prevDir[bone][1] * dir[0],
        ];
        const len = Math.hypot(axis[0], axis[1], axis[2]);
        if (len > 1e-3) {
          const unitAxis = [axis[0] / len, axis[1] / len, axis[2] / len];
          if ((prevSpeed[bone] ?? 0) > 6 && prevAxis[bone]) {
            const dot = unitAxis[0] * prevAxis[bone][0] + unitAxis[1] * prevAxis[bone][1] + unitAxis[2] * prevAxis[bone][2];
            if (dot < 0) reversals += 1;
          }
          prevAxis[bone] = unitAxis;
        }
      }
      prevDir[bone] = dir;
      prevSpeed[bone] = dw;
      if (dw > worstDeg) { worstDeg = dw; worstBone = bone; }
    }
    if (worstDeg < 1.0) holds += 1;
    series.push({ t: Number(samples[i].time.toFixed(3)), deg: Number(worstDeg.toFixed(2)), bone: worstBone });
  }
  const pick = (obj) => Object.entries(obj).sort((x, y) => y[1] - x[1]).slice(0, 8)
    .map(([bone, deg]) => ({ bone, deg: Number(deg.toFixed(2)) }));
  return {
    total,
    samples: samples.length,
    step_seconds: step,
    local: pick(localMax),
    world: pick(worldMax),
    jerk: pick(jerkMax),
    reversals,
    worst_jerk: { deg: Number(worstJerk.deg.toFixed(2)), bone: worstJerk.bone, t: Number(Number(worstJerk.t).toFixed(2)) },
    hold_ratio: series.length ? holds / series.length : 0,
    series,
  };
};

/** 从片段数据里读 pipeline 侧的指标，和浏览器实测摆在一起（闭环：数据 <= 上界，实测也不能更高）。 */
function pipelineStats(words) {
  const out = {};
  for (const word of words) {
    const file = `${MOTIONS}/${word}.json`;
    if (!fs.existsSync(file)) continue;
    const clip = JSON.parse(fs.readFileSync(file, 'utf-8'));
    out[word] = {
      duration: Number(clip.duration?.toFixed?.(3) ?? clip.duration),
      frames: clip.frames.length,
      filter: clip.filter ?? null,
    };
  }
  return out;
}

const vite = await ensureVite();
const backend = await ensureBackend();
const browser = await chromium.launch({
  args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader'],
});
const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
const errors = [];
page.on('pageerror', (err) => errors.push(String(err.message)));
page.on('console', (msg) => { if (msg.type() === 'error') errors.push(msg.text()); });

await page.goto(`${BASE}?ws=${encodeURIComponent(WS)}`, { waitUntil: 'load' });
await page.waitForFunction(() => window.__voxsign?.state?.().ready === true, undefined, { timeout: 90000 });
await wait(1200);
const state = await page.evaluate(() => window.__voxsign.state());
console.log(`词典：${state.clips.length} 个片段 / ${state.words.length} 个词`);

const stage = await page.locator('#stage').boundingBox();
const words = await page.evaluate(() => window.__voxsign.hand.words());
console.log('演示词：', words.join(' '));

// ---------------------------------------------------------------- 1) 11 个词的保持时刻对照表
const plan = await page.evaluate((list) => window.__voxsign.hand.demo({ words: list, rate: 1.0 }), words);
const segments = await page.evaluate((list) => window.__voxsign.plan(list, { rate: 1.0 }).segments, words);
const framingCloseup = await page.evaluate(() => window.__voxsign.framing('closeup'));
console.log(`手势演示时间轴：${plan.words.length} 个词 / ${plan.total.toFixed(2)}s；取景 ${JSON.stringify(framingCloseup)}`);
fs.rmSync(SHEET_FRAMES, { recursive: true, force: true });
fs.mkdirSync(SHEET_FRAMES, { recursive: true });
for (let i = 0; i < segments.length; i += 1) {
  const seg = segments[i];
  const at = seg.start + (seg.out - seg.in) * 0.55;   // 词打到最饱满的那一刻（保持段中后段）
  await page.evaluate((time) => window.__voxsign.seekSequence(time), at);
  await wait(60);
  await page.screenshot({ clip: stage, path: `${SHEET_FRAMES}/${String(i).padStart(2, '0')}-${seg.word}.png` });
}
pil(SHEET_SCRIPT, SHEET_FRAMES, `${OUT}/hand-demo-sheet.png`);
// 同一批帧再出一张"只看手"的放大表：手型对不对，得放大才看得清
pil(SHEET_SCRIPT, SHEET_FRAMES, `${OUT}/hand-demo-hands.png`, '0.62,0.92');
fs.rmSync(SHEET_FRAMES, { recursive: true, force: true });

// 单帧大图：上半身取景，能同时看见脸和手
const framingUpper = await page.evaluate(() => window.__voxsign.framing('upper'));
await page.evaluate((time) => window.__voxsign.seekSequence(time), segments[0].start + (segments[0].out - segments[0].in) * 0.55);
await wait(60);
await page.screenshot({ path: `${OUT}/hand-demo.png` });
console.log(`单帧取景：${JSON.stringify(framingUpper)}`);

// ---------------------------------------------------------------- 2) 一句话的 GIF（手部特写）
const sentencePlan = await page.evaluate(
  ({ text, rate }) => window.__voxsign.hand.demo({ words: text.split(' '), rate }),
  { text: SENTENCE.join(' '), rate: GIF_RATE },
);
const total = await page.evaluate(() => window.__voxsign.hand.state().total);
await page.evaluate(() => window.__voxsign.framing('closeup'));
fs.rmSync(FRAMES, { recursive: true, force: true });
fs.mkdirSync(FRAMES, { recursive: true });
for (let i = 0; i < GIF_FRAMES; i += 1) {
  const at = (total * i) / (GIF_FRAMES - 1) * 0.99;
  await page.evaluate((time) => window.__voxsign.seekSequence(time), at);
  await wait(50);
  await page.screenshot({ clip: stage, path: `${FRAMES}/f${String(i).padStart(2, '0')}.png` });
}
pil(GIF_SCRIPT, FRAMES, `${OUT}/hand-demo.gif`, String(Math.round((total / GIF_FRAMES) * 1000)));
fs.rmSync(FRAMES, { recursive: true, force: true });
console.log(`GIF：${SENTENCE.join(' ')}（${total.toFixed(2)}s，${GIF_FRAMES} 帧）`);

// ---------------------------------------------------------------- 3) 在浏览器里量"抽不抽"
const bones = await page.evaluate(() => window.__voxsign.hand.bones());
const hand = await page.evaluate(SAMPLE_SCRIPT, { bones, step: SAMPLE_STEP });
const worstWorld = hand.world[0] ?? { bone: null, deg: 0 };
const worstJerk = hand.jerk[0] ?? { bone: null, deg: 0 };
console.log(`浏览器实测（${SENTENCE.join(' ')}，${hand.total.toFixed(2)}s，${hand.samples} 个采样点）：`);
console.log(`  世界速度 最大 ${worstWorld.deg} 度/帧@30（${worstWorld.bone}）= ${(worstWorld.deg * 30).toFixed(0)} 度/秒`);
console.log(`  抖动     最大 ${worstJerk.deg} 度/帧²（${worstJerk.bone} @ ${hand.worst_jerk.t}s）`);
console.log(`  转轴反向 ${hand.reversals} 次 | 保持段占比 ${(hand.hold_ratio * 100).toFixed(0)}%`);

const report = {
  generated_by: 'voxsign-web/demo-hand.mjs',
  generated_at: new Date().toISOString(),
  framing: { upper: framingUpper, closeup: framingCloseup },
  words,
  sentence: SENTENCE,
  gif_rate: GIF_RATE,
  sample_step_seconds: SAMPLE_STEP,
  rendered: {
    max_local_deg_per_frame: hand.local[0]?.deg ?? 0,
    max_world_deg_per_frame: worstWorld.deg,
    max_world_deg_per_second: Number((worstWorld.deg * 30).toFixed(1)),
    max_world_bone: worstWorld.bone,
    max_jerk_deg_per_frame2: worstJerk.deg,
    max_jerk_bone: hand.worst_jerk.bone,
    max_jerk_at_seconds: hand.worst_jerk.t,
    reversals: hand.reversals,
    hold_ratio: Number(hand.hold_ratio.toFixed(3)),
    top_local: hand.local,
    top_world: hand.world,
    top_jerk: hand.jerk,
  },
  speed_series_deg_per_frame: hand.series.map((s) => s.deg),
  pipeline: pipelineStats([...new Set([...words, ...SENTENCE])]),
  note: '浏览器里量的是 three.js 混合之后真正写到骨骼上的世界姿态（含拼接交叉淡化）；pipeline 里量的是片段数据（录像空间的合成世界速度）',
  console_errors: errors,
};
fs.writeFileSync(`${OUT}/hand-demo-report.json`, JSON.stringify(report, null, 2), 'utf-8');

await browser.close();
await stop(vite);
await stop(backend);
console.log('控制台报错:', errors.length ? errors.join(' | ') : '(none)');
console.log('产物：docs/hand-demo.png · hand-demo-sheet.png · hand-demo-hands.png · hand-demo.gif · hand-demo-report.json');
process.exit(errors.length ? 1 : 0);
