// Browser test of the web page. Starts `pnlast serve --simulate --bridge` (a box without hardware),
// then clicks: the four tabs, placement, a disturbance, the first-day tests, scenario list, net load by
// hand, Start (wrong and right network name), live view, STOP button, logs. Usage: node tests/ui_test.js  (needs Playwright + Chromium). Prints ALL OK or FEL.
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
  // an installed box in a folder: one version that "runs", and a zip of a newer one to upload
  const installDir = path.join(logDir, 'opt');
  fs.mkdirSync(path.join(installDir, 'versions', '0.0.1-installed'), { recursive: true });
  fs.writeFileSync(path.join(installDir, 'current'), '0.0.1-installed\n');
  const newZip = path.join(logDir, 'chaos-box-9.9.9.zip');
  const py = process.env.PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
  const srv = spawn(py, ['-m', 'pnlast', 'serve', '--simulate', '--host', '127.0.0.1', '--port', String(PORT),
                         '--token', TOKEN, '--log-dir', logDir, '--bridge', 'portA,portB',
                         '--state-dir', path.join(logDir, 'state'), '--install-dir', installDir, '--service-addr', '127.0.0.1'],
                    { cwd: ROOT, stdio: ['ignore', 'inherit', 'inherit'], env: { ...process.env, PYTHONUNBUFFERED: '1' } });
  require('child_process').execFileSync(py, ['-c', `
import sys, zipfile
with zipfile.ZipFile(sys.argv[1], "w") as z:
    for n, t in (("pnlast/__init__.py", 'VERSION = "9.9.9"\\n'), ("pnlast/__main__.py", "pass\\n"), ("pnlast/server.py", "pass\\n"), ("pnlast/web/index.html", "<html></html>")):
        z.writestr("chaos-box-9.9.9/" + n, t)
`, newZip]);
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
    const tab = async name => { await page.click(`#tabs button[data-go="${name}"]`); };
    const text = sel => page.textContent(sel);
    // the four tabs, in Josef's order
    ok((await page.locator('#tabs button').allTextContents()).join(',') === 'Trafik,Scenarier,Hälsa,Logg', 'four tabs: Trafik, Scenarier, Hälsa, Logg');
    await page.waitForFunction(() => document.querySelector('#placeChip').textContent.includes('Where is the box'));
    ok(await page.locator('#dist').isVisible() && !(await page.locator('#scen').isVisible()), 'Trafik is the first tab');

    // no disturbance before the placement is confirmed
    await page.click('#distBtn');
    await page.waitForFunction(() => document.querySelector('#distMsg').textContent.includes('where the box is connected'));
    ok(true, 'disturbance refused before the placement is confirmed');

    // Hälsa: the box, placement, first-day tests
    await page.click('#placeChip');
    await page.waitForFunction(() => document.querySelector('#healthBody').textContent.includes('No problems found'));
    ok((await text('#heardA')).includes('192.168.1.3') && (await text('#heardB')).includes('et200sp'), 'Hälsa shows the neighbours the box hears');
    await page.selectOption('#mTap', 'after_box');
    await page.click('#placeHeard');
    await page.waitForFunction(() => document.querySelector('#placeChip').textContent.includes('between 192.168.1.3'));
    ok((await text('#placeNow')).includes('between 192.168.1.3 (plc-1, port-002) and 192.168.1.10 (et200sp, port-001)'), 'placement confirmed and shown in the top bar');
    await page.click('#firstTable button[data-test="drop"]');
    await page.waitForFunction(() => document.querySelector('#firstMsg').textContent.includes('bench loop'));
    ok(true, 'first-day test refused until the bench loop is confirmed');
    await page.check('#benchOk');
    for (const t of ['bridge', 'transparent', 'lldp', 'netem', 'drop', 'break', 'jitter', 'gapfilter', 'gap']) {
      await page.click(`#firstTable button[data-test="${t}"]`);
      await page.waitForFunction(id => { const b = document.querySelector(`#firstTable button[data-test="${id}"]`); return b && !b.disabled && b.closest('tr').querySelector('.pill.yes'); }, t, { timeout: 8000 });
    }
    ok((await page.locator('#firstTable .pill.yes').count()) === 9, 'nine first-day tests run from buttons, all yes (simulated box)');
    await page.screenshot({ path: path.join(shots, 'halsa.png'), fullPage: true });

    // Trafik: a silent break with the three knobs, stopped with the same button
    await tab('trafik');
    // frame gaps: frames in a row and times per hour, with the analyzer's limits as marks
    await page.click('#faultCards [data-fault="gap"]');
    ok(await page.locator('#dHourRow').isVisible() && !(await page.locator('#dEveryRow').isVisible()), 'frame gaps are set per hour');
    await page.waitForFunction(() => document.querySelectorAll('#dMarks .mark').length === 3);
    ok((await text('#dMarks')).includes('2 gaps in a row'), 'the marks name the analyzer limits: ' + (await text('#dMarks')));
    await page.click('#dMarks .mark.red');
    ok((await page.inputValue('#dLevel')) === '2', 'a click on a mark sets the level to that limit');
    await page.fill('#dHour', '10');
    ok((await text('#dMarks')).includes('20 missing frames per hour'), 'frames per hour are worked out');
    await page.click('#faultCards [data-fault="jitter"]');
    ok((await text('#dMarks')).includes('1000 µs') && (await text('#dMarks')).includes('2000 µs'), 'jitter marks at 50 and 100 % of a 2 ms cycle');
    // shield current: the control is there, with the simulated injector
    await page.click('#faultCards [data-fault="shield"]');
    ok((await text('#dMarks')).includes('30 mA') && (await text('#dMarks')).includes('100 mA'), 'shield current marks at 30 and 100 mA');
    ok(!(await page.locator('#dDir').isVisible()), 'no direction for shield current');
    await page.fill('#dLevel', '40'); await page.fill('#dTime', '30');
    await page.click('#distBtn');
    await page.waitForFunction(() => /measured (3[6-9]|4[0-4]) mA/.test(document.querySelector('#distNow').textContent), null, { timeout: 12000 });
    ok(true, 'the measured shield current reaches the asked level');
    await page.click('#stopBtn');
    await page.waitForFunction(() => document.querySelector('#distBtn').textContent === 'START', null, { timeout: 4000 });
    await page.click('#faultCards [data-fault="break"]');
    ok(await page.locator('#dEveryRow').isVisible(), 'HUR OFTA is shown for the silent break');
    await page.fill('#dLevel', '300'); await page.fill('#dEvery', '2'); await page.fill('#dTime', '60');
    await page.selectOption('#dDir', 'to_devices');
    await page.click('#distBtn');
    await page.waitForFunction(() => document.querySelector('#distBtn').textContent === 'STOP');
    ok((await text('#distNow')).includes('silent break of 300 ms every 2 s, towards the devices'), 'disturbance running: ' + await text('#distNow'));
    ok(await page.locator('#dstate').isVisible(), 'DISTURBING shown in the top bar');
    await page.screenshot({ path: path.join(shots, 'trafik-disturbing.png'), fullPage: true });
    await page.waitForTimeout(3000);
    ok((await text('#distBtn')) === 'STOP', 'heartbeat keeps the disturbance going past the dead-man time');
    await page.click('#stopBtn');
    await page.waitForFunction(() => document.querySelector('#distBtn').textContent === 'START', null, { timeout: 3000 });
    ok((await text('#distNow')).includes('stopped'), 'the red STOP ends the disturbance');
    await tab('logg');
    await page.waitForFunction(() => [...document.querySelectorAll('#logTable a')].some(a => a.textContent.includes('storning-break')));
    ok(true, 'the disturbance has a step log under Logg');

    await tab('scenarier');
    await page.waitForSelector('#scenTable tr.click');
    ok((await page.locator('#scenTable tr.click').count()) >= 6, 'scenario list shows the scenarios');
    await page.waitForFunction(() => document.querySelector('#state').textContent === 'IDLE');
    ok(await page.locator('#stopBtn').isVisible(), 'STOP visible');

    // a scenario: check shows the plan
    await page.locator('#scenTable tr.click', { hasText: '02-dcp' }).click();
    await page.waitForFunction(() => document.querySelector('#plan').textContent.includes('OK: within'));
    ok((await page.inputValue('#scenText')).includes('dcp_identify'), 'scenario text loaded');
    // your own scripts: save an edited copy, see it in the list, a broken one is refused, delete it again
    await page.fill('#scenText', (await page.inputValue('#scenText')).replace(/^name = .*$/m, 'name = "My own DCP test"'));
    await page.click('#scenSave');
    await page.waitForFunction(() => document.querySelector('#scenMsg').textContent.includes('Type a name'));
    await page.fill('#scenSaveName', '20-my-test');
    await page.click('#scenSave');
    await page.waitForFunction(() => document.querySelector('#scenMsg').textContent.includes('Saved as 20-my-test.toml'));
    ok((await text('#scenTable')).includes('My own DCP test') && (await text('#scenTable')).includes('your own'), 'a script is saved on the box from the page and listed as your own');
    ok(await page.locator('#scenDelete').isVisible() && (await text('#scenName')) === '20-my-test.toml', 'the saved script is the one that is open');
    await page.fill('#scenText', 'this is [not a script');
    await page.click('#scenSave');
    await page.waitForFunction(() => document.querySelector('#scenMsg').textContent.includes('Not saved'));
    ok((await text('#scenMsg')).includes('cannot be read'), 'a script that cannot be read is not saved: ' + await text('#scenMsg'));
    await page.setInputFiles('#scenFile', { name: 'Uploaded Test.toml', mimeType: 'text/plain',
      buffer: Buffer.from('name = "Uploaded"\nnetwork = "rigg"\n[[step]]\nname = "p"\nmodule = "pause"\nhold_s = 5\n') });
    await page.waitForFunction(() => document.querySelector('#scenUpMsg').textContent.includes('Saved as uploaded-test.toml'));
    ok((await text('#scenTable')).includes('Uploaded'), 'a script file is uploaded from the computer');
    const [sdl] = await Promise.all([page.waitForEvent('download'), page.click('#scenDownload')]);
    ok(sdl.suggestedFilename() === 'uploaded-test.toml', 'and downloaded again: ' + sdl.suggestedFilename());
    page.once('dialog', d => d.accept());
    await page.click('#scenDelete');
    await page.waitForFunction(() => document.querySelector('#scenUpMsg').textContent.includes('Deleted uploaded-test.toml'));
    await page.locator('#scenTable tr.click', { hasText: '20-my-test' }).click();
    page.once('dialog', d => d.accept());
    await page.click('#scenDelete');
    await page.waitForFunction(() => document.querySelector('#scenUpMsg').textContent.includes('Deleted 20-my-test.toml'));
    ok(!(await text('#scenTable')).includes('your own') && !(await page.locator('#scenDelete').isVisible()), 'own scripts are deleted, the ones of the program cannot be');
    // ARP scenario needs --allow-high
    await page.locator('#scenTable tr.click', { hasText: '03-broadcast' }).click();
    await page.waitForFunction(() => document.querySelector('#plan').textContent.includes('Will not run'));
    await page.check('#allowHigh');
    await page.waitForFunction(() => document.querySelector('#plan').textContent.includes('OK: within'));
    ok(true, 'ARP scenario: refused, then OK with --allow-high');
    await page.uncheck('#allowHigh');

    // net load by hand (Trafik)
    await tab('trafik');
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
    await tab('logg');
    await page.waitForFunction(() => document.querySelectorAll('#logTable a').length >= 3, null, { timeout: 5000 });
    ok(true, 'logs listed');
    await page.screenshot({ path: path.join(shots, 'stopped.png'), fullPage: true });

    // a script that needs the box in another link: the banner names the two addresses and waits for the button
    await tab('scenarier');
    await page.locator('#scenTable tr.click', { hasText: '11-storning' }).click();
    await page.waitForFunction(() => document.querySelector('#plan').textContent.includes('box between 192.168.1.1 and 192.168.1.5'));
    await page.fill('#netName', 'rigg');
    await page.click('#runBtn');
    await page.waitForSelector('#moveBar', { state: 'visible' });
    ok((await text('#moveText')) === 'Please move the box to be between 192.168.1.1 and 192.168.1.5', 'the script asks to move the box: ' + (await text('#moveText')));
    await page.screenshot({ path: path.join(shots, 'move-box.png') });
    await page.click('#movedBtn');
    await page.waitForSelector('#moveBar', { state: 'hidden', timeout: 8000 });
    await page.waitForFunction(() => document.querySelector('#placeChip').textContent.includes('192.168.1.5'));
    ok(true, 'after "I moved it" the script goes on and the placement is the new one');
    await page.click('#stopBtn');
    await page.waitForFunction(() => document.querySelector('#state').textContent === 'IDLE', null, { timeout: 4000 });

    // the box itself (Hälsa): ports, clock, new version, restart, diagnostics
    await tab('halsa');
    page.on('dialog', d => d.accept());
    await page.waitForFunction(() => document.querySelectorAll('#portTable select').length === 4);
    ok((await page.inputValue('#portTable select[data-port="portA"]')) === 'PORT_PLC', 'ports: the four sockets and their use are shown');
    await page.selectOption('#portTable select[data-port="portC"]', 'PORT_PLC');
    await page.click('#portSave');
    await page.waitForFunction(() => document.querySelector('#portMsg').textContent.includes('same use'));
    ok(true, 'ports: two sockets cannot have the same use');
    await page.selectOption('#portTable select[data-port="portA"]', 'PORT_LOAD');
    await page.click('#portSave');
    await page.waitForFunction(() => document.querySelector('#portMsg').textContent.includes('restarts now'));
    await page.waitForFunction(() => document.querySelector('#portTable select[data-port="portC"]').value === 'PORT_PLC');
    ok(true, 'ports: saved, and the program is told to restart');
    await page.selectOption('#portTable select[data-port="portC"]', 'PORT_LOAD');
    await page.selectOption('#portTable select[data-port="portA"]', 'PORT_PLC');
    await page.click('#portSave');
    await page.waitForFunction(() => document.querySelector('#portTable select[data-port="portA"]').value === 'PORT_PLC' && document.querySelector('#portMsg').textContent.includes('restarts now'));
    ok((await text('#svcNow')).includes(`Service port: http://127.0.0.1:${PORT}/ on usb-service`), 'service port shown: ' + (await text('#svcNow')));
    ok((await page.locator('#portTable tr[data-port="usb-service"] select').count()) === 0, 'the USB adapter cannot be given a PROFINET role');
    ok((await text('#clockNow')).includes('No time server'), 'clock: says that it is not checked');
    await page.fill('#clockServer', 'not a name');
    await page.click('#clockSave');
    await page.waitForFunction(() => document.querySelector('#clockMsg').textContent.includes('type the name'));
    await page.fill('#clockServer', '192.168.1.1');
    await page.click('#clockSave');
    await page.waitForFunction(() => document.querySelector('#clockNow').textContent.includes('0.120 s behind'));
    ok(true, 'clock: ' + (await text('#clockNow')));
    await page.waitForSelector('#updFile');
    // signed versions: a key is put in, then a zip without its signature is refused; the key is removed again
    ok((await text('#updBody')).includes('No key is in the box') && !(await page.locator('#updSig').count()), 'signing: without a key the page says that versions are not checked');
    await page.fill('#keyText', 'not a key');
    await page.click('#keySave');
    await page.waitForFunction(() => document.querySelector('#keyMsg').textContent.includes('not a public key'));
    await page.fill('#keyText', 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl test');
    await page.click('#keySave');
    await page.waitForSelector('#updSig');
    ok((await text('#updBody')).includes('only takes versions signed') && (await text('#keyFp')).startsWith('SHA256:'), 'signing: the key is in, shown with its fingerprint: ' + await text('#keyFp'));
    await page.setInputFiles('#updFile', newZip);
    await page.click('#updUpload');
    await page.waitForFunction(() => document.querySelector('#updMsg').textContent.includes('Choose the signature file'));
    await page.setInputFiles('#updSig', { name: 'x.sig', mimeType: 'text/plain', buffer: Buffer.from('-----BEGIN SSH SIGNATURE-----\nAAAA\n-----END SSH SIGNATURE-----\n') });
    await page.click('#updUpload');
    await page.waitForFunction(() => document.querySelector('#updMsg').textContent.includes('Not accepted'));
    ok(/does NOT fit|cannot check signatures/.test(await text('#updMsg')), 'signing: a zip with a wrong signature is refused: ' + await text('#updMsg'));
    await page.click('#keyDel');            // allowed here: the test reaches the page on the service port
    await page.waitForFunction(() => document.querySelector('#updBody').textContent.includes('No key is in the box'));
    ok(true, 'signing: the key is removed on the service port');
    await page.setInputFiles('#updFile', path.join(ROOT, 'tests', 'ui_test.js'));
    await page.click('#updUpload');
    await page.waitForFunction(() => document.querySelector('#updMsg').textContent.includes('not a zip'));
    ok(true, 'version: a file that is no version is refused');
    await page.setInputFiles('#updFile', newZip);
    await page.click('#updUpload');
    await page.waitForFunction(() => document.querySelector('#updBody').textContent.includes('Uploaded and checked: version 9.9.9'));
    ok((await text('#updSha')).length === 64, 'version: uploaded, checked and shown with its fingerprint');
    await page.screenshot({ path: path.join(shots, 'system.png'), fullPage: true });
    await page.click('#updInstall');
    await page.waitForFunction(() => document.querySelector('#updNow').textContent.includes('kept from before: 0.0.1-installed'));
    ok(fs.readFileSync(path.join(installDir, 'current'), 'utf8').startsWith('9.9.9-'), 'version: installed, the one before is kept');
    await page.click('#updBack');
    await page.waitForFunction(() => document.querySelector('#updNow').textContent.includes('kept from before: 9.9.9-'));
    ok(fs.readFileSync(path.join(installDir, 'current'), 'utf8').trim() === '0.0.1-installed', 'version: going back works');
    await page.click('#pwRestart');
    await page.waitForFunction(() => document.querySelector('#pwMsg').textContent.includes('restarts now'));
    const [dl] = await Promise.all([page.waitForEvent('download'), page.click('#diagBtn')]);
    ok(/^chaosbox-diagnostics-.*\.zip$/.test(dl.suggestedFilename()), 'diagnostics downloaded: ' + dl.suggestedFilename());

    // guided calibration of the injector's current sensor (Hälsa)
    await page.waitForSelector('#calBegin');
    ok((await text('#calNow')).includes('Calibrated'), 'simulated injector starts calibrated');
    await page.click('#calBegin');
    await page.waitForFunction(() => document.querySelector('#calStep').textContent.includes('build the test loop'));
    await page.click('#calNext');
    for (let i = 0; i < 3; i++) {
      await page.waitForFunction(n => document.querySelector('#calStep').textContent.includes(`level ${n} of 3`), i + 1);
      if (i === 0) {
        await page.click('#calNext');
        await page.waitForFunction(() => document.querySelector('#calMsg').textContent.includes('type the current'));
        ok(true, 'calibration: a level is not passed without a typed value');
      }
      await page.waitForTimeout(1500);
      const ref = await text('#calSim');
      await page.fill('#calRef', ref);
      if (i === 1) await page.screenshot({ path: path.join(shots, 'calibration.png'), fullPage: true });
      await page.click('#calNext');
    }
    await page.waitForFunction(() => document.querySelector('#calStep').textContent.includes('the factor is stored'), null, { timeout: 5000 });
    await page.waitForFunction(() => document.querySelector('#calNow').textContent.includes('the three levels agree'));
    ok(true, 'calibration: three levels, factor stored: ' + (await text('#calNow')));
    await page.click('#calClose');
    await page.waitForSelector('#calBegin');

    // Esc stops too
    await tab('trafik');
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
    await page.setViewportSize({ width: 390, height: 844 });
    await page.evaluate(() => window.scrollTo(0, 0));
    for (const t of ['trafik', 'scenarier', 'halsa', 'logg']) {
      await tab(t);
      await page.waitForTimeout(300);
      const wide = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
      ok(!wide, `phone width: nothing outside the screen on ${t}`);
      await page.screenshot({ path: path.join(shots, `phone-${t}.png`), fullPage: true });
    }
    // a laptop on the service port: the plain address gives the page with its access code
    await page.goto(`http://127.0.0.1:${PORT}/`);
    ok(page.url().endsWith(`/?token=${TOKEN}`), 'service port: the plain address opens the page with the access code');
    await page.waitForFunction(() => document.querySelector('#state').textContent === 'IDLE');
    ok(errors.length === 0, 'no page errors ' + errors.join('; '));
  } catch (e) {
    ok(false, 'exception: ' + e.message + ' // ' + (await page.textContent('#calStep').catch(() => '')) + ' // ' + (await page.textContent('#calMsg').catch(() => '')));
  } finally {
    await browser.close();
    srv.kill();
  }
  clearTimeout(killer);
  console.log(fails ? 'FEL' : 'ALL OK');
  process.exit(fails ? 1 : 0);
})();
