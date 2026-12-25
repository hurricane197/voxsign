/**
 * M5 的"基本演示"：一条命令跑出能看的演示产物。
 *
 *   cd voxsign-web && node demo.mjs
 *
 * 产出（都落在 docs/）：
 *   demo-1-双通道.png   左数字人 + 右字幕流 + 底部控制（手动打了一句话之后）
 *   demo-2-术语后台.png 20 条术语一张表，来源栏看得出哪条被后台改过
 *   demo-3-演示排练.png 3 分钟脚本连跑 3 遍、连绿 3 遍
 *   demo-数字人.gif     数字人打"你好我老师"的十几帧
 *
 * 和 verify-m*.mjs 同一套路：靠 window.__voxsign 钩子驱动，不靠 sleep 猜状态；
 * 自己起 vite + 后端（已经在跑就直接用），端口 5190/8022，不和验收脚本抢。
 */
import { chromium } from 'playwright';
import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';

const VITE_PORT = Number(process.env.DEMO_VITE_PORT || 5190);
const WS_PORT = Number(process.env.DEMO_WS_PORT || 8022);
const PYTHON = process.env.VOXSIGN_PYTHON || 'python';
const HERE = new URL('.', import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, '$1');
const PIPELINE = `${HERE}../pipeline`;
const BASE = `http://localhost:${VITE_PORT}/`;
const WS = `ws://127.0.0.1:${WS_PORT}/ws/session`;
const HTTP = `http://127.0.0.1:${WS_PORT}`;
const OUT = `${HERE}docs`;
const FRAMES = `${OUT}/demo-frames`;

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
  if (await waitForUrl(BASE, 1200)) return null;          // 已经开着就直接用
  const child = spawn('npm', ['run', 'dev', '--', '--port', String(VITE_PORT), '--strictPort'], {
    cwd: HERE, shell: true, stdio: ['ignore', 'pipe', 'pipe'],
  });
  if (!(await waitForUrl(BASE, 60000))) {
    child.kill();
    throw new Error('vite dev 起不来（60s 超时）');
  }
  return child;
}

async function ensureBackend() {
  if (await waitForUrl(`${HTTP}/health`, 1500)) return null;
  const child = spawn(PYTHON, ['server.py', '--asr', 'replay', '--port', String(WS_PORT)], {
    cwd: PIPELINE, shell: true, stdio: ['ignore', 'pipe', 'pipe'],
  });
  if (!(await waitForUrl(`${HTTP}/health`, 60000))) {
    child.kill();
    throw new Error(`python 后端起不来（${PYTHON} server.py；先 pip install fastapi uvicorn）`);
  }
  return child;
}

/** 一帧一帧地拍 #stage，再用 PIL 拼成 GIF（PIL 是唯一的额外依赖；没有就跳过 GIF，不影响截图）。 */
function buildGif() {
  const code = `
import sys, glob
from PIL import Image
frames = sorted(glob.glob(sys.argv[1] + "/*.png"))
if not frames: sys.exit("没有帧")
ims = [Image.open(f).convert("RGB") for f in frames]
w = min(i.width for i in ims); h = min(i.height for i in ims)
scale = min(1.0, 640 / w)
size = (int(w * scale), int(h * scale))
ims = [i.resize(size) for i in ims]
ims[0].save(sys.argv[2], save_all=True, append_images=ims[1:], duration=110, loop=0)
print("gif:", sys.argv[2], len(ims), "帧", size[0], "x", size[1])
`;
  const result = spawnSync(PYTHON, ['-c', code, FRAMES, `${OUT}/demo-数字人.gif`], { encoding: 'utf-8' });
  if (result.stdout) process.stdout.write(result.stdout);
  if (result.status !== 0) console.log('（没拼成 GIF，跳过：PIL 没装？截图不受影响）', result.stderr?.trim() ?? '');
}

const vite = await ensureVite();
const backend = await ensureBackend();
fs.mkdirSync(OUT, { recursive: true });
fs.rmSync(FRAMES, { recursive: true, force: true });
fs.mkdirSync(FRAMES, { recursive: true });

const browser = await chromium.launch({
  args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader'],
});
const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 2 });
const errors = [];
page.on('pageerror', (error) => errors.push(`pageerror: ${error.message}`));

await page.goto(`${BASE}?ws=${encodeURIComponent(WS)}`, { waitUntil: 'load' });
await page.waitForFunction(() => window.__voxsign?.state?.().ready === true, undefined, { timeout: 60000 });
await page.waitForFunction(() => Boolean(window.__voxsign?.m5), undefined, { timeout: 30000 });
console.log('数字人已加载：', (await page.evaluate(() => window.__voxsign.state().clips.length)) + ' 个动作片段');

// ---------------------------------------------------------------- 1) 双通道
const sentence = '老师 今天 上课 讲 问题 我 不懂';
await page.evaluate((text) => window.__voxsign.m5.manual(text), sentence);
await wait(900);                                  // 让它打到第二、三个词，截图里看得出在动
const stream = await page.evaluate(() => window.__voxsign.asr.subtitles().map((s) => `${s.source}:${s.text}`));
console.log('手动那句进了字幕流：', JSON.stringify(stream));
await page.screenshot({ path: `${OUT}/demo-1-双通道.png` });

// ---------------------------------------------------------------- 2) 数字人 GIF
// 逐帧"定格"采样，而不是按真实播放去拍：swiftshader 下截一帧比动画走得还慢，
// 傻等 250ms 的话镜头早就播完了，后几帧全是同一个静止姿势。
// 这里用 M2 的 seekSequence 把动作按时间轴逐点定住，帧帧都不同，GIF 才真的在动。
const stage = await page.locator('#stage').boundingBox();
const seq = await page.evaluate(() => window.__voxsign.sequence(['你', '好', '我', '老师'], { rate: 1 }));
const FRAME_COUNT = 13;
for (let i = 0; i < FRAME_COUNT; i += 1) {
  const at = (seq.total * i) / (FRAME_COUNT - 1) * 0.97;
  await page.evaluate((time) => window.__voxsign.seekSequence(time), at);
  await wait(90);                                  // 让 rAF 把这一帧画出来
  await page.screenshot({ clip: stage, path: `${FRAMES}/f${String(i).padStart(2, '0')}.png` });
}
buildGif();
fs.rmSync(FRAMES, { recursive: true, force: true });

// ---------------------------------------------------------------- 3) 术语后台
await page.evaluate(() => window.__voxsign.m5.adminOpen());
await wait(400);
const admin = await page.evaluate(() => window.__voxsign.m5.admin().counts);
console.log('术语后台：', JSON.stringify(admin));
await page.screenshot({ path: `${OUT}/demo-2-术语后台.png` });
await page.evaluate(() => document.getElementById('admin-close').click());

// ---------------------------------------------------------------- 4) 演示排练（连绿 3 遍）
await page.evaluate(() => window.__voxsign.m5.demoOpen());
for (let i = 0; i < 3; i += 1) await page.evaluate(() => window.__voxsign.m5.demoRun({ fast: true }));
const demoState = await page.evaluate(() => window.__voxsign.m5.demo());
console.log(`演示排练：连绿 ${demoState.consecutive} 遍`);
if (demoState.consecutive < 3) throw new Error(`演示没连绿 3 遍（${demoState.consecutive}）`);
await page.screenshot({ path: `${OUT}/demo-3-演示排练.png` });

// 收场：别把仓库里的约定表留成改过的样子
await page.evaluate(() => window.__voxsign.m5.adminReset('定理'));
await browser.close();
await stop(vite);
await stop(backend);
console.log('控制台报错:', errors.length ? errors.join(' | ') : '(none)');
console.log('产物：docs/demo-1-双通道.png · demo-2-术语后台.png · demo-3-演示排练.png · demo-数字人.gif');
// 显式退出：spawn 的子进程管道会一直挂着事件循环，不写这行脚本跑完也不肯结束。
process.exit(errors.length ? 1 : 0);
