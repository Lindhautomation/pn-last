// Browser test of the web page (phase 2). Starts `pnlast serve --simulate`, then clicks:
// scenario list, quick test, Start (wrong and right network name), live view, STOP button,
// logs. Usage: node tests/ui_test.js  (needs Playwright + Chromium). Prints ALL OK or FEL.
const { chromium } = require('playwright');
const { spawn } = require('child_process');
const path = require('path');
const fs = require('fs');
const os = require('os');

const ROOT = path.resolve(__dirname, '..');
const PORT = 8470 + Math.floor(Math.random() * 500);
const TOKEN = 'uitest';
const logDir = fs.mkdtempSync(path.join(os.tmpdir(), 'pnlast-ui-'));
const shots = path.join(ROOT, 'tests', 'screenshots');
fs.mkdirSync(shots, { recursive: true });
let fails = 0;
const ok = (c, m) => { console.log((c ? 'OK  ' : 'FEL ') + m); if (!c) fails++; };

(async () => {
  const py = process.env.PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
  const srv = spawn(py, ['-m', 'pnlast', 'serve', '--simulate', '--host', '127.0.0.1', '--port', String(PORT),
                         '--token', TOKEN, '--log-dir', logDir],
                    { cwd: ROOT, stdio: ['ignore', 'inherit', 'inherit'], env: { ...process.env, PYTHONUNBUFFERED: '1' } });
  // wait until the server answers (max 20 s)
  for (let i = 0; i < 100; i++) {
    try { const r = await fetch(`http://127.0.0.1:${PORT}/`); if (r.ok) break; } catch (e) { /* not up yet */ }
    await new Promise(r => setTimeout(r, 200));
  }
  const killer = setTimeout(() => { console.log('FEL timeout'); srv.kill(); process.exit(1); }, 120000);
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1400, height: 1000 } });
  const errors = [];
  page.on('pageerror', e => errors.push(String(e)));
  try {
    await page.goto(`http://127.0.0.1:${PORT}/?token=${TOKEN}`);
    await page.waitForSelector('#scenTable tr.click');
    ok((await page.locator('#scenTable tr.click').count()) >= 6, 'scenario list shows the scenarios');
    await page.waitForFunction(() => document.querySelector('#state').textContent === 'IDLE');
    ok(await page.locator('#stopBtn').isVisible(), 'STOP visible');

    // a scenario: check shows the plan
    await page.locator('#scenTable tr.click', { hasText: '02-dcp' }).click();
    await page.waitForFunction(() => document.querySelector('#plan').textContent.includes('OK: within'));
    ok((await page.inputValue('#scenText')).includes('dcp_identify'), 'scenario text loaded');
    // ARP scenario needs --allow-high
    await page.locator('#scenTable tr.click', { hasText: '03-broadcast' }).click();
    await page.waitForFunction(() => document.querySelector('#plan').textContent.includes('Will not run'));
    await page.check('#allowHigh');
    await page.waitForFunction(() => document.querySelector('#plan').textContent.includes('OK: within'));
    ok(true, 'ARP scenario: refused, then OK with --allow-high');
    await page.uncheck('#allowHigh');

    // quick test
    await page.selectOption('#qModule', 'dcp_identify');
    await page.fill('#qRate', '40');
    await page.selectOption('#qRateKind', 'rate_fps');
    await page.fill('#qHold', '20');
    await page.waitForFunction(() => document.querySelector('#runWhat').textContent.includes('quick test dcp_identify'));
    await page.waitForFunction(() => document.querySelector('#plan').textContent.includes('OK: within'));
    await page.fill('#netName', 'fel');
    await page.click('#runBtn');
    await page.waitForFunction(() => document.querySelector('#plan').textContent.includes("type the network name"));
    ok(true, 'wrong network name refused');
    await page.fill('#netName', 'rigg');
    await page.click('#runBtn');
    await page.waitForFunction(() => document.querySelector('#state').textContent === 'RUNNING');
    await page.waitForFunction(() => document.querySelector('#lvFps').textContent.includes('dcp_identify'), null, { timeout: 5000 });
    const fps = await page.textContent('#lvFps');
    ok(/dcp_identify (39|40|41)/.test(fps), 'live view shows ~40 frames/s: ' + fps);
    ok((await page.textContent('#lvStep')).includes('1/1'), 'live view shows the step');
    await page.waitForTimeout(2500);
    await page.screenshot({ path: path.join(shots, 'running.png') });

    // STOP (also checks the heartbeat kept it running past the 5 s dead-man)
    await page.waitForTimeout(4000);
    ok((await page.textContent('#state')) === 'RUNNING', 'heartbeat keeps the run going past the dead-man time');
    await page.click('#stopBtn');
    await page.waitForFunction(() => document.querySelector('#state').textContent === 'IDLE', null, { timeout: 3000 });
    await page.waitForFunction(() => document.querySelector('#lastRun').textContent.includes('stopped'));
    ok(true, 'STOP stops the run');
    await page.waitForFunction(() => document.querySelectorAll('#logTable a').length >= 2, null, { timeout: 5000 });
    ok(true, 'logs listed');
    await page.screenshot({ path: path.join(shots, 'stopped.png'), fullPage: true });

    // Esc stops too
    await page.fill('#netName', 'rigg');
    await page.click('#runBtn');
    await page.waitForFunction(() => document.querySelector('#state').textContent === 'RUNNING');
    await page.keyboard.press('Escape');
    await page.waitForFunction(() => document.querySelector('#state').textContent === 'IDLE', null, { timeout: 3000 });
    ok(true, 'Esc stops the run');

    // narrow screen: STOP still visible
    await page.setViewportSize({ width: 600, height: 900 });
    await page.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
    const box = await page.locator('#stopBtn').boundingBox();
    ok(box && box.y >= 0 && box.y < 900, 'STOP stays on screen when scrolled (narrow window)');
    ok(errors.length === 0, 'no page errors ' + errors.join('; '));
  } catch (e) {
    ok(false, 'exception: ' + e.message);
  } finally {
    await browser.close();
    srv.kill();
  }
  clearTimeout(killer);
  console.log(fails ? 'FEL' : 'ALL OK');
  process.exit(fails ? 1 : 0);
})();
