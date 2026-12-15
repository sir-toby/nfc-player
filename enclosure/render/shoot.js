// Rendert die Ansichten aus index.html als PNG nach out/ (über einen lokalen HTTP-Server).
// Aufruf: node render/shoot.js outside,xray,file:gehaeuse   (DIR=v2 für die Variante 2)
// PLAYWRIGHT_CORE: Pfad zu playwright-core, falls nicht über require auffindbar.
// CHROMIUM: Chromium-Binary (Default /usr/bin/chromium).
const { chromium } = require(process.env.PLAYWRIGHT_CORE || 'playwright-core');
const http = require('http');
const fs = require('fs');
const path = require('path');

const root = path.resolve(__dirname, '..');
const types = { '.html': 'text/html', '.js': 'text/javascript', '.stl': 'model/stl' };
const server = http.createServer((req, res) => {
  const f = path.join(root, decodeURIComponent(req.url.split('?')[0]));
  if (!f.startsWith(root) || !fs.existsSync(f)) { res.writeHead(404); return res.end(); }
  res.writeHead(200, { 'Content-Type': types[path.extname(f)] || 'application/octet-stream' });
  fs.createReadStream(f).pipe(res);
}).listen(0, '127.0.0.1');

server.on('listening', async () => {
  const port = server.address().port;
  const browser = await chromium.launch({
    executablePath: process.env.CHROMIUM || '/usr/bin/chromium',
    args: ['--headless', '--no-sandbox', '--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader'],
  });
  const page = await browser.newPage({ viewport: { width: 1200, height: 900 } });
  page.on('console', m => console.log('console:', m.text()));
  page.on('pageerror', e => console.log('pageerror:', e.message));
  for (const view of (process.argv[2] || 'outside,xray,exploded,top').split(',')) {
    const d = process.env.DIR ? `&dir=${process.env.DIR}` : '';
    const q = (view.startsWith('file:') ? `file=${view.slice(5)}` : `view=${view}`) + d;
    await page.goto(`http://127.0.0.1:${port}/render/index.html?${q}`);
    await page.waitForFunction(() => window.__done, null, { timeout: 120000 });
    await page.screenshot({ path: path.join(root, 'out', `${view.replace('file:', 'druck_')}${process.env.DIR ? '_' + process.env.DIR : ''}.png`) });
    console.log('wrote', view);
  }
  await browser.close();
  server.close();
});
