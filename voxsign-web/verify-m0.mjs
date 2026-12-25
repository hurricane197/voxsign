import { chromium } from 'playwright';
import fs from 'node:fs';

fs.mkdirSync('docs', { recursive: true });

const browser = await chromium.launch({
  args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader'],
});
const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });

const errors = [];
page.on('console', (m) => { if (m.type() === 'error') errors.push(m.text()); });
page.on('pageerror', (e) => errors.push('pageerror: ' + e.message));

await page.goto('http://localhost:5173/', { waitUntil: 'load' });

// 等状态栏出现"模型已加载"
await page.waitForFunction(
  () => /模型已加载|加载失败/.test(document.getElementById('status')?.textContent ?? ''),
  { timeout: 40000 }
);

const status = await page.evaluate(() => document.getElementById('status').textContent);

const gl = await page.evaluate(() => {
  const c = document.querySelector('canvas');
  const ctx = c?.getContext('webgl2') ?? c?.getContext('webgl');
  if (!ctx) return { ok: false };
  const dbg = ctx.getExtension('WEBGL_debug_renderer_info');
  return {
    ok: !ctx.isContextLost(),
    renderer: dbg ? ctx.getParameter(dbg.UNMASKED_RENDERER_WEBGL) : 'n/a',
    width: c.width,
    height: c.height,
  };
});

// 再等一会儿，确保模型完全渲染进画面
await page.waitForTimeout(3000);
await page.screenshot({ path: 'docs/m0-screenshot.png' });

// 检查画面是否不是纯色背景（说明数字人真的画出来了）
const nonEmpty = await page.evaluate(async () => {
  const c = document.querySelector('canvas');
  const bmp = await createImageBitmap(c);
  const off = new OffscreenCanvas(bmp.width, bmp.height);
  const ctx2 = off.getContext('2d');
  ctx2.drawImage(bmp, 0, 0);
  const { data } = ctx2.getImageData(0, 0, bmp.width, bmp.height);
  const seen = new Set();
  for (let i = 0; i < data.length; i += 4 * 97) {
    seen.add(`${data[i] >> 4},${data[i + 1] >> 4},${data[i + 2] >> 4}`);
  }
  return { distinctColorBuckets: seen.size };
});

console.log('STATUS   :', status);
console.log('WEBGL    :', JSON.stringify(gl));
console.log('PIXELS   :', JSON.stringify(nonEmpty));
console.log('ERRORS   :', errors.length ? errors.join(' | ') : '(none)');

await browser.close();
