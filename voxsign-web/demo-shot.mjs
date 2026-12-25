import { chromium } from 'playwright';
import { spawn } from 'node:child_process';
import fs from 'node:fs';

const PORT = 5187;
const baseUrl = `http://localhost:${PORT}/`;
const cwd = new URL('.', import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, '$1');

const child = spawn('npm', ['run', 'dev', '--', '--port', String(PORT), '--strictPort'], {
  cwd, shell: true, stdio: ['ignore', 'pipe', 'pipe'],
});
const stop = () => { try { child.kill(); } catch {} };
process.on('exit', stop);

await new Promise((res) => {
  const t = setInterval(() => {
    if (/ready in|Local:/.test(child.stdout.read()?.toString() ?? '')) { clearInterval(t); res(); }
  }, 300);
  setTimeout(() => { clearInterval(t); res(); }, 25000);
});
await new Promise((r) => setTimeout(r, 1500));

const browser = await chromium.launch({ args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader'] });
const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
page.on('pageerror', (e) => console.log('[pageerror]', e.message));

await page.goto(baseUrl, { waitUntil: 'load' });
await page.waitForFunction(() => window.__voxsign?.state?.().ready === true, { timeout: 90000 });
await page.waitForTimeout(1500);

const state = await page.evaluate(() => window.__voxsign.state());
console.log('词库:', state.words.length, '| 片段:', state.clips.length, '| 素材:', [...new Set(state.clips.map(c => String(c.source).split(':')[0]))].join(','));

// 输入一句话，点「打这句话」
const SENTENCE = '老师 今天 上课 说 问题 我 不懂 [疑问]';
await page.fill('#gloss-input', SENTENCE);
await page.click('#btn-gloss');
await page.waitForTimeout(1500);
await page.screenshot({ path: 'docs/demo-1-sentence.png' });

// 停在句子中段再拍一张，证明真的在打（不是停在静止姿势）
await page.evaluate(() => window.__voxsign.seekSequence(4.0));
await page.waitForTimeout(600);
await page.screenshot({ path: 'docs/demo-2-midsentence.png' });

console.log('句长:', (await page.textContent('#sequence-info'))?.trim());
console.log('HUD:', await page.textContent('#status'));
console.log('序列信息:', (await page.textContent('#sequence-info'))?.trim().slice(0, 160));
console.log('素材角标:', (await page.textContent('#source-badge'))?.trim());

await browser.close();
stop();
process.exit(0);
