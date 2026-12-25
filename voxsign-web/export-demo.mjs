/**
 * 自然感对比演示：同一句话分别按「改前（每个词抬起放下）」与「改后（一句话只抬一次手）」
 * 离屏逐帧渲染，左右拼成一段视频。画面底部居中有说明字幕；
 * 两侧用的是同一套第五轮动作库（IK 自然臂姿 + 腕锥/掌心限位）；
 * 差异只在拼接策略（hold 窗口），其余观感提升两侧共享。
 *
 *   cd voxsign-web
 *   VOXSIGN_PYTHON=../pipeline/.venv-mac/bin/python node export-demo.mjs
 *   node export-demo.mjs --text "老师 今天 上课 说 问题 我 不懂" --out ../docs/demo-compare.mp4
 *
 * 和 export-lesson.mjs 同一个套路：seek 到确定位置再截图，可复现。不依赖后端（直接喂词表）。
 */
import { chromium } from 'playwright';
import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';

const VITE_PORT = Number(process.env.DEMO_VITE_PORT || 5194);
const HERE = new URL('.', import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, '$1');
const DOCS = `${HERE}docs`;
const BASE = `http://localhost:${VITE_PORT}/`;

function arg(name, fallback = null) {
  const i = process.argv.indexOf(`--${name}`);
  return i >= 0 && process.argv[i + 1] && !process.argv[i + 1].startsWith('--') ? process.argv[i + 1] : fallback;
}
const FPS = Number(arg('fps', 15));
const RATE = Number(arg('rate', 1.0));
const PAUSE = 0.8;                       // 句间停顿：放手语区回静止 + 喘口气
const OUT = path.resolve(arg('out', `${DOCS}/demo-compare.mp4`));
const FRAMES = `${DOCS}/demo-frames`;
const TEXT = arg('text', '老师 今天 上课 说 问题 我 不懂 为什么');
const SENTENCES = TEXT.split('|').map((s) => s.trim().split(/\s+/).filter(Boolean));

const wait = (ms) => new Promise((r) => setTimeout(r, ms));
async function waitForUrl(url, timeoutMs) {
  const started = Date.now();
  while (Date.now() - started < timeoutMs) {
    try { if ((await fetch(url)).ok) return true; } catch { /* 还没起来 */ }
    await wait(400);
  }
  return false;
}

let vite = null;
if (!(await waitForUrl(BASE, 1200))) {
  vite = spawn('npm', ['run', 'dev', '--', '--port', String(VITE_PORT), '--strictPort'], { cwd: HERE, shell: true, stdio: 'ignore' });
  if (!(await waitForUrl(BASE, 60000))) { vite.kill('SIGTERM'); throw new Error('vite 起不来'); }
}
const enc = spawnSync('ffmpeg', ['-hide_banner', '-encoders'], { encoding: 'utf-8' });
if (!enc.stdout || !/libx264/.test(enc.stdout)) throw new Error('需要带 libx264 的 ffmpeg');

fs.rmSync(FRAMES, { recursive: true, force: true });
const browser = await chromium.launch({ args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader'] });
const page = await browser.newPage({ viewport: { width: 1200, height: 760 }, deviceScaleFactor: 1 });
await page.goto(BASE, { waitUntil: 'load', timeout: 180000 });
await page.waitForFunction(() => window.__voxsign?.state?.().ready === true, undefined, { timeout: 180000 });
await page.evaluate(() => { window.__voxsign.framing('upper'); window.__voxsign.pauseLoop(true); });
// 画面里叠一行说明（录制时才注入，不进产品代码）
const setLabel = (text, color) => page.evaluate(([t, c]) => {
  let el = document.getElementById('demo-label');
  if (!el) {
    el = document.createElement('div');
    el.id = 'demo-label';
    Object.assign(el.style, { position: 'absolute', left: '16px', top: '14px', zIndex: 50, padding: '8px 14px',
      borderRadius: '8px', font: '600 18px/1.2 -apple-system, "PingFang SC", sans-serif', color: '#fff',
      background: 'rgba(0,0,0,.55)', letterSpacing: '1px', pointerEvents: 'none' });
    document.getElementById('stage').append(el);
  }
  el.textContent = t;
  el.style.borderLeft = `6px solid ${c}`;
}, [text, color]);
// 底部居中、限宽两行的固定字幕（左下/右下是应用自己的控件，顶部是变体标签）：两侧共用的修复项，避免误以为只来自右侧拼接策略
const setCaption = (text) => page.evaluate((t) => {
  let el = document.getElementById('demo-caption');
  if (!el) {
    el = document.createElement('div');
    el.id = 'demo-caption';
    Object.assign(el.style, { position: 'absolute', left: '50%', bottom: '14px', transform: 'translateX(-50%)', zIndex: 50, padding: '6px 12px',
      maxWidth: '330px', textAlign: 'center',
      borderRadius: '8px', font: '500 14px/1.3 -apple-system, "PingFang SC", sans-serif', color: '#dbe7ff',
      background: 'rgba(0,0,0,.45)', letterSpacing: '.5px', pointerEvents: 'none' });
    document.getElementById('stage').append(el);
  }
  el.textContent = t;
}, text);
await setCaption('两侧同一动作库：IK 自然臂姿 · 腕锥/掌心限位 · 袖子弹簧步进；差异只在拼接策略');

const stage = await page.$('#stage');
const counts = {};
for (const variant of [{ key: 'before', hold: false, label: '改前：每个词都抬起 → 放下', color: '#ff7a7a' },
  { key: 'after', hold: true, label: '改后：一句话只抬一次手，词间在手语区过渡', color: '#8ef0a0' }]) {
  const dir = `${FRAMES}/${variant.key}`;
  fs.mkdirSync(dir, { recursive: true });
  setLabel(variant.label, variant.color);
  // 循环已冻结：微动层 / 身体语言层由下面逐帧手动推进（dt 固定 = 1/FPS，可复现）
  await page.evaluate(() => { window.__voxsign.idle.set(true); window.__voxsign.follow.reset(); });
  let frame = 0;
  for (const words of SENTENCES) {
    const plan = await page.evaluate(([w, r, h]) => window.__voxsign.sequence(w, { rate: r, hold: h }), [words, RATE, variant.hold]);
    if (!plan) continue;
    const steps = Math.max(1, Math.round((plan.total + PAUSE) * FPS));
    for (let i = 0; i < steps; i += 1) {
      await page.evaluate(([t, dt]) => {
        window.__voxsign.seekSequence(t);
        window.__voxsign.idle.step(dt, true);
        window.__voxsign.follow.step(dt);
        // 袖口 / 头发 / 衣摆是弹簧骨骼，要按时间步长推进（步长 0 会把它们钉在原地，袖子翘成尖角）
        for (let k = 0; k < 4; k += 1) window.__voxsign.settle(dt / 4);
      }, [Math.min(i / FPS, plan.total), 1 / FPS]);
      await wait(30);
      await stage.screenshot({ path: `${dir}/f${String(frame).padStart(6, '0')}.png`, timeout: 300000 });
      frame += 1;
    }
  }
  counts[variant.key] = frame;
  console.log(`${variant.key}: ${frame} 帧 / ${(frame / FPS).toFixed(1)}s`);
}
await browser.close();
if (vite) vite.kill('SIGTERM');

// 两侧帧数不同（改后更短）：短的一侧用最后一帧补齐，再左右拼接
const pad = Math.abs(counts.before - counts.after);
const padBefore = counts.before < counts.after;
const filter = `[0:v]${padBefore ? `tpad=stop_mode=clone:stop=${pad},` : ''}setsar=1[a];` +
  `[1:v]${padBefore ? '' : `tpad=stop_mode=clone:stop=${pad},`}setsar=1[b];[a][b]hstack=inputs=2,pad=ceil(iw/2)*2:ceil(ih/2)*2[v]`;
const proc = spawnSync('ffmpeg', ['-y', '-framerate', String(FPS), '-i', `${FRAMES}/before/f%06d.png`,
  '-framerate', String(FPS), '-i', `${FRAMES}/after/f%06d.png`, '-filter_complex', filter, '-map', '[v]',
  '-c:v', 'libx264', '-preset', 'medium', '-crf', '20', '-pix_fmt', 'yuv420p', '-movflags', '+faststart', OUT],
{ encoding: 'utf-8' });
if (proc.status !== 0) throw new Error(`编码失败：${proc.stderr?.slice(-800)}`);
fs.rmSync(FRAMES, { recursive: true, force: true });
console.log(`视频：${path.relative(HERE, OUT)}（${(fs.statSync(OUT).size / 1024 / 1024).toFixed(1)} MB，${Math.max(counts.before, counts.after) / FPS}s）`);
