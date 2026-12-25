/**
 * M6 任务 6.4：把**课前预生成**出来的整节课方案渲染成视频。
 *
 *   cd voxsign-web
 *   node export-lesson.mjs                                  # 用 pipeline/cache/lessons 里最新的一份讲稿
 *   node export-lesson.mjs --lesson ../pipeline/cache/lessons/xxxx.json --out ../docs/lesson-video.mp4
 *   node export-lesson.mjs --text "今天讲函数和方程。" --out ../docs/lesson-video.mp4
 *
 * 为什么不是"录屏"：录屏会把握手、切窗口、网络抖动一并录进去，演示视频交给别人看就露怯。
 * 这里走的是**离屏逐帧渲染**：按预生成方案的时间轴，一帧一帧 seek 到确定的位置再截图
 * （和 render-poses.mjs 同一个套路），所以同一份讲稿渲两次得到的视频逐帧一致，可复现。
 *
 * 画面是**整页**（左数字人 / 右字幕流）：答辩时要给人看的正是"双通道"这件事本身。
 * 字幕用页面上那条真正的字幕流（`__voxsign.showSubtitle`），不是后期贴的字幕条——
 * 页面显示什么，视频里就是什么。
 *
 * 编码：优先 mp4（H.264，`libx264`）；找不到带 H.264 的 ffmpeg 就退成 webm（VP9，Chromium 自带的那份），
 * 再不行就退成 GIF + PNG 序列（`--gif` 显式要）。**不假装成功**：报告里写清楚用的是哪个编码器。
 */
import { chromium } from 'playwright';
import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';

const VITE_PORT = Number(process.env.DEMO_VITE_PORT || 5193);
const WS_PORT = Number(process.env.DEMO_WS_PORT || 8025);
const PYTHON = process.env.VOXSIGN_PYTHON || 'python';
const HERE = new URL('.', import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, '$1');
const PIPELINE = `${HERE}../pipeline`;
const DOCS = `${HERE}docs`;
const CACHE = `${PIPELINE}/cache/lessons`;
const BASE = `http://localhost:${VITE_PORT}/`;
const WS = `ws://127.0.0.1:${WS_PORT}/ws/session`;

function arg(name, fallback = null) {
  const i = process.argv.indexOf(`--${name}`);
  return i >= 0 && process.argv[i + 1] && !process.argv[i + 1].startsWith('--') ? process.argv[i + 1] : fallback;
}
const flag = (name) => process.argv.includes(`--${name}`);

const FPS = Number(arg('fps', 30));
const RATE = Number(arg('rate', 1.15));       // 演示语速：比 1.0 快一点，整节课视频不至于太拖
const PAUSE = Number(arg('pause', 0.6));      // 句间停顿（秒）
const FRAMING = arg('framing', 'upper');      // 取景：upper 上半身 / closeup 手部特写 / full 全身
const OUT = path.resolve(arg('out', `${DOCS}/lesson-video.mp4`));
const FRAMES = `${DOCS}/lesson-frames`;
const LESSON_ARG = arg('lesson', null);
const TEXT_ARG = arg('text', null);
const WANT_GIF = flag('gif');
const KEEP = flag('keep-frames');

const wait = (ms) => new Promise((r) => setTimeout(r, ms));

async function waitForUrl(url, timeoutMs) {
  const started = Date.now();
  while (Date.now() - started < timeoutMs) {
    try { if ((await fetch(url)).ok) return true; } catch { /* 还没起来 */ }
    await wait(400);
  }
  return false;
}

async function stop(child) {
  if (!child?.pid) return;
  try {
    if (process.platform === 'win32') spawnSync('taskkill', ['/pid', String(child.pid), '/T', '/F'], { stdio: 'ignore' });
    else child.kill('SIGTERM');
  } catch { /* 已经没了 */ }
}

async function ensureVite() {
  if (await waitForUrl(BASE, 1200)) return null;
  const child = spawn('npm', ['run', 'dev', '--', '--port', String(VITE_PORT), '--strictPort'], { cwd: HERE, shell: true, stdio: 'ignore' });
  if (!(await waitForUrl(BASE, 60000))) { await stop(child); throw new Error('vite 起不来'); }
  return child;
}

async function ensureBackend() {
  if (await waitForUrl(`http://127.0.0.1:${WS_PORT}/health`, 1500)) return null;
  const child = spawn(PYTHON, ['server.py', '--asr', 'replay', '--port', String(WS_PORT)], { cwd: PIPELINE, shell: true, stdio: 'ignore' });
  if (!(await waitForUrl(`http://127.0.0.1:${WS_PORT}/health`, 60000))) { await stop(child); throw new Error('后端起不来'); }
  return child;
}

/** 找一份能编码的 ffmpeg：环境变量 > PATH > imageio-ffmpeg（自带 H.264）> Chromium 自带（只有 VP9）。 */
function findEncoder() {
  const probe = (exe) => {
    const out = spawnSync(exe, ['-hide_banner', '-encoders'], { encoding: 'utf-8' });
    if (out.status !== 0 || !out.stdout) return null;
    return { exe, h264: /libx264/.test(out.stdout), vp9: /libvpx-vp9/.test(out.stdout) };
  };
  const candidates = [];
  if (process.env.VOXSIGN_FFMPEG) candidates.push(process.env.VOXSIGN_FFMPEG);
  candidates.push('ffmpeg');
  const py = spawnSync(PYTHON, ['-c', 'import imageio_ffmpeg;print(imageio_ffmpeg.get_ffmpeg_exe())'], { encoding: 'utf-8' });
  if (py.status === 0 && py.stdout.trim()) candidates.push(py.stdout.trim());
  const pw = process.env.LOCALAPPDATA && `${process.env.LOCALAPPDATA}/ms-playwright`;
  if (pw && fs.existsSync(pw)) {
    for (const dir of fs.readdirSync(pw)) {
      if (!dir.startsWith('ffmpeg-')) continue;
      const exe = `${pw}/${dir}/ffmpeg-win64.exe`;
      if (fs.existsSync(exe)) candidates.push(exe);
    }
  }
  for (const exe of candidates) {
    const info = probe(exe);
    if (info && (info.h264 || info.vp9)) return info;
  }
  return null;
}

function encode(encoder, framesPattern, out) {
  const isMp4 = out.toLowerCase().endsWith('.mp4') && encoder.h264;
  const args = isMp4
    ? ['-y', '-framerate', String(FPS), '-i', framesPattern, '-c:v', 'libx264', '-preset', 'medium',
       '-crf', '20', '-pix_fmt', 'yuv420p', '-movflags', '+faststart', out]
    : ['-y', '-framerate', String(FPS), '-i', framesPattern, '-c:v', 'libvpx-vp9', '-b:v', '3M',
       '-pix_fmt', 'yuv420p', out.replace(/\.mp4$/i, '.webm')];
  const proc = spawnSync(encoder.exe, args, { encoding: 'utf-8' });
  if (proc.status !== 0) throw new Error(`编码失败：${proc.stderr?.slice(-800)}`);
  return isMp4 ? out : out.replace(/\.mp4$/i, '.webm');
}

function makeGif(pngDir, out) {
  const code = `
import sys, glob
from PIL import Image
files = sorted(glob.glob(sys.argv[1] + "/*.png"))
pick = files[::2]                       # 每两帧取一帧，GIF 不至于太大
ims = [Image.open(f).convert("RGB").resize((720, 450)) for f in pick]
if ims:
    ims[0].save(sys.argv[2], save_all=True, append_images=ims[1:], duration=int(1000/15), loop=0)
print("gif:", sys.argv[2], len(ims))
`;
  const proc = spawnSync(PYTHON, ['-c', code, pngDir, out], { encoding: 'utf-8' });
  if (proc.stdout) process.stdout.write(proc.stdout);
  return proc.status === 0;
}

// ------------------------------------------------------------------ 取讲稿
async function loadLesson() {
  if (TEXT_ARG) return { name: '临时讲稿', sentences: null, text: TEXT_ARG };
  const file = LESSON_ARG
    ? path.resolve(LESSON_ARG)
    : fs.existsSync(CACHE)
      ? (() => {
          const files = fs.readdirSync(CACHE).filter((f) => f.endsWith('.json'))
            .map((f) => `${CACHE}/${f}`).sort((a, b) => fs.statSync(b).mtimeMs - fs.statSync(a).mtimeMs);
          return files[0] ?? null;
        })()
      : null;
  if (!file) throw new Error('没有讲稿：先跑 python pregen.py --script 讲稿.txt，或用 --text');
  return JSON.parse(fs.readFileSync(file, 'utf-8'));
}

const lesson = await loadLesson();
const vite = await ensureVite();
const backend = await ensureBackend();
const encoder = findEncoder();
if (!encoder) {
  console.log('没有可用的 ffmpeg（H.264 或 VP9 都没有）：将只输出 PNG 序列 + GIF（--gif）');
} else {
  console.log(`编码器：${encoder.exe}（H.264 ${encoder.h264 ? '有' : '无'} / VP9 ${encoder.vp9 ? '有' : '无'}）`);
}

fs.rmSync(FRAMES, { recursive: true, force: true });
fs.mkdirSync(FRAMES, { recursive: true });

const browser = await chromium.launch({ args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader'] });
const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 });
const errors = [];
page.on('pageerror', (e) => errors.push(e.message));
await page.goto(`${BASE}?ws=${encodeURIComponent(WS)}`, { waitUntil: 'load' });
await page.waitForFunction(() => window.__voxsign?.state?.().ready === true, undefined, { timeout: 60000 });
await page.evaluate((mode) => window.__voxsign.framing(mode), FRAMING);
await page.evaluate(() => window.__voxsign.pauseLoop(false));

// 讲稿：优先用预生成缓存里的句子方案（就是课中会命中的那一份）
let sentences = lesson.sentences;
if (!sentences) {
  const res = await fetch(`http://127.0.0.1:${WS_PORT}/api/pregen`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ text: lesson.text, name: lesson.name }),
  });
  if (!res.ok) throw new Error(`/api/pregen ${res.status}`);
  sentences = (await res.json()).lesson.sentences;
}

let frame = 0;
const rows = [];
for (let si = 0; si < sentences.length; si += 1) {
  const sentence = sentences[si];
  const words = (sentence.queue ?? []).map((item) => item.word);
  if (!words.length) continue;
  await page.evaluate((s) => window.__voxsign.showSubtitle({
    id: `L${s.index + 1}`, text: s.text, display: s.display, gloss: s.gloss, mode: 'sign', reason: null,
    confidence: null, source: 'pregen', cached: true, missing: s.missing, not_in_library: s.not_in_library,
  }), { ...sentence, index: si });
  const plan = await page.evaluate(([w, r]) => window.__voxsign.sequence(w, { rate: r }), [words, RATE]);
  if (!plan) { console.log(`跳过第 ${si + 1} 句（一个动作都没匹配上）`); continue; }
  const total = plan.total + PAUSE;
  const steps = Math.max(1, Math.round(total * FPS));
  for (let i = 0; i < steps; i += 1) {
    await page.evaluate((t) => window.__voxsign.seekSequence(t), Math.min(i / FPS, plan.total));
    await wait(30);
    await page.screenshot({ path: `${FRAMES}/f${String(frame).padStart(6, '0')}.png` });
    frame += 1;
  }
  rows.push({
    index: si + 1, text: sentence.text, display: sentence.display, words,
    fingerspell: (sentence.queue ?? []).filter((item) => item.kind === 'fingerspell').map((item) => item.word),
    total: Number(total.toFixed(2)), frames: steps,
  });
  console.log(`第 ${si + 1} 句 ${sentence.text} -> ${words.join(' ')} / ${total.toFixed(1)}s / ${steps} 帧`);
}

await browser.close();
await stop(vite);
await stop(backend);

const report = {
  tool: 'M6 任务 6.4 整节课视频导出',
  generated_at: new Date().toISOString(),
  lesson: lesson.name ?? '临时讲稿',
  framing: FRAMING, rate: RATE, fps: FPS, pause_s: PAUSE,
  sentences: rows,
  frames: frame,
  duration_s: Number((frame / FPS).toFixed(2)),
  encoder: encoder ? { exe: encoder.exe, h264: encoder.h264, vp9: encoder.vp9 } : null,
  output: null,
  gif: null,
  console_errors: errors,
};

if (encoder) {
  const pattern = `${FRAMES}/f%06d.png`;
  report.output = encode(encoder, pattern, OUT) ? path.relative(HERE, OUT) : null;
  report.output_bytes = fs.statSync(OUT).size;
  console.log(`视频：${report.output}（${(report.output_bytes / 1024 / 1024).toFixed(1)} MB，${report.duration_s}s）`);
} else {
  console.log(`逐帧图：${FRAMES}（${frame} 帧）——没有 ffmpeg，视频没出来，这是**失败**，别当成功`);
}
if (WANT_GIF) {
  const gif = `${DOCS}/lesson-video.gif`;
  report.gif = makeGif(FRAMES, gif) ? gif : null;
}
fs.writeFileSync(`${DOCS}/m6-export-report.json`, JSON.stringify(report, null, 2));
console.log(`报告：docs/m6-export-report.json（${frame} 帧 / ${report.duration_s}s）`);
console.log('控制台报错:', errors.length ? errors.join(' | ') : '(none)');
if (!KEEP && encoder) fs.rmSync(FRAMES, { recursive: true, force: true });
process.exit(encoder ? 0 : 1);
