/**
 * 目视检查重定向：把若干词在各时间点上的姿态拼成一张对照表。
 *
 *   cd voxsign-web && node render-poses.mjs             # 默认 5 个手写占位词
 *   node render-poses.mjs 我 你 谢谢 函数 老师            # 也可以自己点词
 *
 * 产出 docs/pose-sheet.png（行＝词，列＝动作的 20% / 50% / 80%）。
 * 为什么需要它：自动验收只能证明"数据格式对、旋转忠实于输入关键点"，
 * 证明不了"看着像不像人"。真值来自 pipeline/synth_signs.py 里的姿势定义
 * （比如 谢谢 = 手在胸前、掌心向前），对着看就知道重定向有没有把手臂拧错。
 */
import { chromium } from 'playwright';
import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';

const VITE_PORT = Number(process.env.DEMO_VITE_PORT || 5191);
const WS_PORT = Number(process.env.DEMO_WS_PORT || 8023);
const PYTHON = process.env.VOXSIGN_PYTHON || 'python';
const HERE = new URL('.', import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, '$1');
const PIPELINE = `${HERE}../pipeline`;
const BASE = `http://localhost:${VITE_PORT}/`;
const WS = `ws://127.0.0.1:${WS_PORT}/ws/session`;
const OUT = `${HERE}docs`;
const FRAMES = `${OUT}/pose-frames`;
const WORDS = process.argv.slice(2).length ? process.argv.slice(2) : ['我', '你', '谢谢', '学习', '学校'];
const STOPS = [0.2, 0.5, 0.8];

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

const vite = await ensureVite();
const backend = await ensureBackend();
fs.rmSync(FRAMES, { recursive: true, force: true });
fs.mkdirSync(FRAMES, { recursive: true });

const browser = await chromium.launch({ args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader'] });
const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 2 });
const errors = [];
page.on('pageerror', (e) => errors.push(e.message));
await page.goto(`${BASE}?ws=${encodeURIComponent(WS)}`, { waitUntil: 'load' });
await page.waitForFunction(() => window.__voxsign?.state?.().ready === true, undefined, { timeout: 60000 });

const stage = await page.locator('#stage').boundingBox();
const files = [];

// 第一行永远是"还没播任何动作"的静止姿势：那张脸决定观众第一眼觉得这人正不正常。
const idleShot = `${FRAMES}/idle-0.png`;
await page.screenshot({ clip: stage, path: idleShot });
files.push({ word: '静止', files: [idleShot, idleShot, idleShot] });

for (let wi = 0; wi < WORDS.length; wi += 1) {
  const word = WORDS[wi];
  const plan = await page.evaluate((w) => window.__voxsign.sequence([w], { rate: 1 }), word);
  if (!plan) { console.log(`跳过 ${word}：不在动作库里`); continue; }
  const row = [];
  for (let si = 0; si < STOPS.length; si += 1) {
    await page.evaluate((t) => window.__voxsign.seekSequence(t), plan.total * STOPS[si]);
    await wait(90);
    const file = `${FRAMES}/w${String(wi).padStart(2, '0')}-${si}.png`;
    await page.screenshot({ clip: stage, path: file });
    row.push(file);
  }
  files.push({ word, files: row });
  console.log(`${word}: ${plan.words.length} 个词 / ${plan.total.toFixed(2)}s${plan.missing.length ? ` / 库外 ${plan.missing.join(' ')}` : ''}`);
}

const code = `
import sys, json
from PIL import Image, ImageDraw, ImageFont
rows = json.loads(sys.argv[1])
out = sys.argv[2]
font = None
for path in ("C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/simhei.ttf"):
    try:
        font = ImageFont.truetype(path, 34); break
    except Exception:
        pass
if font is None:
    font = ImageFont.load_default()
pad, gap, label_w = 16, 10, 150
ims = [[Image.open(f).convert("RGB") for f in r["files"]] for r in rows]
# 截图是 2x 高清，直接拼出来是几千像素宽——缩到看得清就行
tile_w = 440
ims = [[im.resize((tile_w, max(1, round(im.height * tile_w / im.width)))) for im in row] for row in ims]
cw = ims[0][0].width
ch = ims[0][0].height
W = label_w + len(ims[0]) * cw + (len(ims[0]) - 1) * gap + pad * 2
H = pad * 2 + len(ims) * ch + (len(ims) - 1) * gap
sheet = Image.new("RGB", (W, H), (18, 20, 24))
d = ImageDraw.Draw(sheet)
for ri, (row, imrow) in enumerate(zip(rows, ims)):
    y = pad + ri * (ch + gap)
    d.text((pad, y + ch // 2 - 18), row["word"], fill=(240, 240, 240), font=font)
    for ci, im in enumerate(imrow):
        sheet.paste(im, (pad + label_w + ci * (cw + gap), y))
sheet.save(out)
print("sheet:", out, sheet.size)
`;
const result = spawnSync(PYTHON, ['-c', code, JSON.stringify(files), `${OUT}/pose-sheet.png`], { encoding: 'utf-8' });
if (result.stdout) process.stdout.write(result.stdout);
if (result.status !== 0) console.log('拼图失败：', result.stderr?.trim());

await browser.close();
await stop(vite);
await stop(backend);
fs.rmSync(FRAMES, { recursive: true, force: true });
console.log('控制台报错:', errors.length ? errors.join(' | ') : '(none)');
process.exit(0);
