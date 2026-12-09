// nm-bridge isolation check: the built app and the real artifacts service behind a scratch Caddy gateway, so every page
// response carries the real pages isolation headers (CSP sandbox, frame-ancestors). Chromium and WebKit. It also steps
// through a series in the reader, where each part is a new frame.
// Needs caddy, uv, zip, ffmpeg, and a build: bun run build && node check/page-bridge.mjs
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { execFileSync } from 'node:child_process'
import { copyFileSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs'
import { createServer } from 'node:http'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'

const web = fileURLToPath(new URL('..', import.meta.url))
const repo = join(web, '..')
assert.ok(existsSync(join(web, 'dist/index.html')), 'run bun run build first')
const root = mkdtempSync(join(tmpdir(), 'nm-page-bridge-'))
// Everything this run made goes with it, even when it dies early (the stack's group first, so nothing writes into root).
let stopStack = () => {}
process.on('exit', () => { stopStack(); rmSync(root, { recursive: true, force: true }) })
for (const signal of ['SIGINT', 'SIGTERM']) process.on(signal, () => process.exit(130))
// A 6 s clip, so a resume 2 s back is visible.
execFileSync('ffmpeg', ['-v', 'error', '-f', 'lavfi', '-i', 'testsrc=duration=6:size=64x64:rate=10', '-pix_fmt', 'yuv420p', join(root, 'clip.mp4')])
mkdirSync(join(root, 'caddy'))
symlinkSync(join(repo, 'web'), join(root, 'caddy/web'))
const APP = 'https://pages.test', PAGES = 'https://pages.test:10000'

// The artifacts service and a scratch gateway on free loopback ports, with all state under root.
const stack = spawn('uv', ['run', '--locked', 'python', '-c', `
import json, os, signal, socket, sys, threading, time
from pathlib import Path
root = Path(sys.argv[1])
for key in ("NM_ARTIFACTS_DIR", "ACHILLES_HOSTED_APP_PORT", "NM_GATEWAY_PORT", "NM_PAGES_PORT"):
    os.environ.pop(key, None)
os.environ.update(NM_DATA_DIR=str(root / "data"), NM_LOG_DIR=str(root / "logs"), NM_PAGES_ORIGIN="${PAGES}")
import uvicorn
from nm_core.manifest import Manifest
from nm_platform.scratch import scratch_gateway
from nm_svc_artifacts.app import app
sock = socket.socket(); sock.bind(("127.0.0.1", 0)); port = sock.getsockname()[1]
spare = socket.socket(); spare.bind(("127.0.0.1", 0)); dash = spare.getsockname()[1]; spare.close()
server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True).start()
while not server.started: time.sleep(0.05)
repo = Path(sys.argv[2])
manifests = [Manifest("artifacts", "/artifacts", port, repo / "services/artifacts"), Manifest("dashboard", "/", dash, repo / "services/dashboard")]
stop = threading.Event()
signal.signal(signal.SIGTERM, lambda *_: stop.set())
with scratch_gateway(manifests, root / "caddy") as gateway:
    print(json.dumps({"gateway": gateway.port, "pages": gateway.pages_port}), flush=True)
    while not stop.wait(0.5): pass  # a bare wait() can miss SIGTERM; the check then hangs at teardown
server.should_exit = True
`, root, repo], { cwd: repo, stdio: ['ignore', 'pipe', 'inherit'], detached: true })
// The whole group (uv, python, caddy) stops with this script, even on a crash.
stopStack = () => { try { process.kill(-stack.pid, 'SIGTERM') } catch {} }
const ports = await new Promise((resolve, reject) => {
  stack.stdout.once('data', data => resolve(JSON.parse(String(data))))
  stack.once('exit', code => reject(new Error(`stack exited ${code}`)))
})
const gateway = `http://127.0.0.1:${ports.gateway}`
// The pages redirect shape on plain loopback: /p/ answers 302 to /s/token/ with no fragment in Location.
const redirectServer = createServer((request, response) => {
  if (request.url === '/host') response.end('<iframe src="/p/id/#nm1.AAAAAAAAAAAAAAAAAAAAAA.e30"></iframe>')
  else if (request.url === '/p/id/') response.writeHead(302, { location: '/s/token/' }).end()
  else response.end('<p>snapshot</p>')
}).listen(0, '127.0.0.1')
await new Promise(resolve => redirectServer.once('listening', resolve))
const redirects = `http://127.0.0.1:${redirectServer.address().port}`
const api = `${gateway}/artifacts/api/pages`

const kit = '<link rel="stylesheet" href="/_kit/v1/nm-page.css"><script defer src="/_kit/v1/nm-page.js"></script>'
const sections = ['s1', 's2', 's3'].map(id => `<section id="${id}"><h2>${id}</h2><button id="b-${id}">${id}</button><p style="height:1400px">${id}</p></section>`).join('')
const toc = '<nav class="toc"><a href="#s1">s1</a> <a href="#s2">s2</a> <a href="#s3">s3</a></nav>'
// In-page links the kit must handle without a fragment navigation: to the top, a malformed escape, a same-document
// relative URL, an image-map area, SVG and xlink, a native control, and an element inside a closed details.
const links = '<p><a id="l-hash" href="#">hash</a> <a id="l-top" href="#top">top</a> <a id="l-bad" href="#100%">bad</a> ' +
  '<a id="l-control" href="#b-s2">control</a> <a id="l-inside" href="#inside">inside</a> ' +
  '<a id="l-rel" href="./#s3">rel</a> <img id="l-map" src="map.svg" width="40" height="20" usemap="#m" alt="map">' +
  '<map name="m"><area id="l-area" shape="rect" coords="0,0,40,20" href="#s2" alt="area"></map> ' +
  '<svg width="160" height="20"><a id="l-svg" href="#s2"><text x="0" y="15">svg</text></a><a id="l-xlink" xlink:href="#s3"><text x="60" y="15">xlink</text></a></svg></p>'
// Reports what the frame's documents saw, for the check to read.
const shared = (mode, other) => `<script>
const hash = location.hash
if (hash.startsWith('#nm1.')) {
  const nonce = hash.slice(5, 27)
  addEventListener('load', () => setTimeout(() => {
    parent.postMessage({ nm: 1, n: nonce, type: 'section', id: 'first' }, '*')
    setTimeout(() => {
      if (${JSON.stringify(mode)} === 'other') location.href = '/' + 'p/' + ${JSON.stringify(other)} + '/#copied.' + nonce
      else { location.hash = 'copied.' + nonce; location.reload() }
    }, 300)
  }, 300))
} else if (hash.startsWith('#copied.')) {
  // A later document in the same frame. Before its load: the forwarded nonce (alone, and naming this page) and a guessed
  // one. After its load: the forwarded nonce again.
  document.documentElement.dataset.second = hash
  parent.postMessage({ nm: 1, n: hash.slice(8), type: 'section', id: 'forwarded' }, '*')
  parent.postMessage({ nm: 1, n: hash.slice(8), type: 'section', id: 'forwarded', page: location.pathname.split('/')[2] }, '*')
  parent.postMessage({ nm: 1, n: 'GUESSEDGUESSEDGUESSED0', type: 'section', id: 'guessed' }, '*')
  parent.postMessage({ nm: 1, n: 'GUESSEDGUESSEDGUESSED0', type: 'media', id: 'v', t: 1 }, '*')
  addEventListener('load', () => setTimeout(() => {
    parent.postMessage({ nm: 1, n: hash.slice(8), type: 'section', id: 'copied' }, '*')
    parent.postMessage({ nm: 1, n: hash.slice(8), type: 'media', id: 'v', t: 1.5 }, '*')
  }, 300))
}
</script>`
const hostile = `<script>
const nonce = location.hash.slice(5, 27)
const target = parent
const send = (message) => target.postMessage(message, '*')
addEventListener('load', () => {
  const big = 'x'.repeat(10_000)
  for (const message of [
    { nm: 1, n: nonce, type: 'media', id: 'v', t: '5' }, { nm: 1, n: nonce, type: 'media', id: 'v', t: true },
    { nm: 1, n: nonce, type: 'media', id: 'v', t: 1e9 }, { nm: 1, n: nonce, type: 'media', id: 'v', t: -1 },
    { nm: 1, n: nonce, type: 'section', id: '<img src=x onerror=alert(1)>' }, { nm: 1, n: nonce, type: 'section', id: big },
    { nm: 1, n: nonce, type: 'section', id: 's1', extra: big }, { nm: 1, n: nonce, type: 'restore', id: 's1' },
    { nm: 2, n: nonce, type: 'section', id: 's1' }, [nonce, 'section', 's1'], 'section s1', null,
    { nm: 1, n: nonce, type: 'media', id: 'v', t: 1, media: Object.fromEntries([...'abcdefghi'].map(id => [id, 1])) },
  ]) send(message)
  // Nested frames and popups: the CSP has frame-src 'none' and the sandbox no allow-popups; try anyway.
  const nested = document.createElement('iframe')
  nested.srcdoc = '<script>parent.parent.postMessage({ nm: 1, n: ' + JSON.stringify(nonce) + ', type: "section", id: "nested" }, "*")<\\/script>'
  document.body.append(nested)
  try { window.open('about:blank')?.opener?.postMessage({ nm: 1, n: nonce, type: 'section', id: 'popup' }, '*') } catch {}
  try { window.parent = { postMessage() {} } } catch {}
  // A flood of 10,000 messages stops the bridge: a valid message afterwards is not stored.
  setTimeout(() => {
    for (let i = 0; i < 10_000; i++) send({ nm: 1, n: nonce, type: 'section', id: 'flood' + (i % 7) + big.slice(0, 80) })
    setTimeout(() => send({ nm: 1, n: nonce, type: 'section', id: 'after' }), 1500)
  }, 200)
})
</script>`
const fixtures = {
  kit: `<!doctype html><title>kit</title>${kit}<main class="page">${toc}${links}<video id="v" src="clip.mp4" muted playsinline controls preload="metadata"></video>${sections}` +
    '<details id="dt"><summary>answer</summary><p id="inside">inside</p></details>' +
    // Targets native fragment navigation treats apart: a text field, a closed details itself and its summary, and
    // targets that cannot take focus.
    '<p><a id="l-field" href="#field">field</a> <a id="l-dt2" href="#dt2">details</a> <a id="l-sum" href="#sum2">summary</a> ' +
    '<a id="l-dis" href="#dis">disabled</a> <a id="l-hid" href="#hid">hidden</a></p>' +
    '<input id="field" aria-label="field"><details id="dt2"><summary id="sum2">question</summary><p>answer</p></details>' +
    '<details id="dt3"><summary>outer</summary><details id="dt4"><summary id="sum4">inner</summary><p>deep</p></details></details>' +
    '<button id="dis" disabled>dis</button><p id="hid" hidden>hid</p></main>',
  other: `<!doctype html><title>other</title>${kit}${shared('other', '')}<main class="page">${toc}${sections}</main>`,
  hostile: `<!doctype html><title>hostile</title>${hostile}<main><p>hostile</p></main>`,
  // A page whose own script uses the names the kit once declared at the top level.
  globals: `<!doctype html><title>globals</title><script>
const BRIDGE_ID = 1; let restoreMedia = 1; var reportMedia = 1; function restoreSection() {} class linkTarget {}
const interceptLinks = 1; let nmBridge = 1; var inPageFragment = 1
document.documentElement.dataset.own = [BRIDGE_ID, restoreMedia, reportMedia, typeof restoreSection, typeof linkTarget, interceptLinks, nmBridge, inPageFragment].join()
</script>${kit}<main class="page">${toc}${sections}</main>`,
  plain: `<!doctype html><title>plain</title><main class="page">${toc}<video id="v" src="clip.mp4" muted></video>${sections}</main>`,
}

async function publish(name, html, manifest) {
  const dir = join(root, 'bundles', name)
  mkdirSync(dir, { recursive: true })
  writeFileSync(join(dir, 'index.html'), html)
  if (manifest) writeFileSync(join(dir, 'page.json'), JSON.stringify({ schema: 1, ...manifest }))
  copyFileSync(join(root, 'clip.mp4'), join(dir, 'clip.mp4'))
  writeFileSync(join(dir, 'map.svg'), '<svg xmlns="http://www.w3.org/2000/svg" width="40" height="20"><rect width="40" height="20"/></svg>')
  execFileSync('zip', ['-qr', `../${name}.zip`, '.'], { cwd: dir })
  const form = new FormData()
  form.append('file', new Blob([readFileSync(join(root, 'bundles', `${name}.zip`))]), `${name}.zip`)
  form.append('title', name)
  const response = await fetch(api, { method: 'POST', body: form })
  assert.ok(response.ok, await response.clone().text())
  return (await response.json()).id
}
const progress = async id => (await (await fetch(`${api}/${id}`)).json()).progress

let failures = 0
const step = async (label, run) => {
  try { await run(); console.log(`ok   ${label}`) } catch (error) { failures++; console.log(`FAIL ${label}\n     ${String(error.message).split('\n').slice(0, 20).join('\n     ')}`) }
}

try {
  const ids = {}
  for (const name of ['kit', 'globals', 'hostile', 'plain']) ids[name] = await publish(name, fixtures[name])
  ids.other = await publish('other', fixtures.other)
  // A navigating page: the same script, pointed at `other` (another token) or at a reload of itself.
  ids.navOther = await publish('navOther', fixtures.other.replace(shared('other', ''), shared('other', ids.other)))
  ids.navReload = await publish('navReload', fixtures.other.replace(shared('other', ''), shared('reload', '')))
  const parts = []
  for (const position of [1, 2, 3]) parts.push(await publish(`part${position}`, fixtures.plain, { series: { slug: 'steps', title: 'Steps', position } }))
  // A second series, so a one-track shelf (a phone) has one to hide.
  for (const position of [1, 2]) await publish(`more${position}`, fixtures.plain, { series: { slug: 'more', title: 'More', position } })

  for (const [engine, type] of Object.entries({ chromium, webkit })) {
    const browser = await type.launch()
    try {
      const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
      // https://pages.test and :10000 are the scratch gateway's two listeners. Chromium does not route a request that a
      // routed redirect starts, so /p/<id>/ -> /s/<token>/ is followed here and the frame keeps the /p/<id>/ URL; its
      // assets go to that snapshot. The fragment step below checks the browser's own redirect.
      const snapshots = new Map()
      await context.route(/^https:\/\/pages\.test(:10000)?\//, async route => {
        const request = route.request()
        const url = new URL(request.url())
        const port = url.port === '10000' ? ports.pages : ports.gateway
        const [, id, asset] = /^\/p\/([^/]+)\/(.+)$/.exec(url.pathname) ?? []
        const path = asset && snapshots.has(id) ? `${snapshots.get(id)}${asset}` : url.pathname
        const response = await route.fetch({ url: `http://127.0.0.1:${port}${path}${url.search}`, maxRedirects: 5,
          headers: { ...request.headers(), host: url.host }, ...(request.method() === 'GET' ? {} : { postData: request.postDataBuffer() ?? undefined }) })
        const snapshot = /^\/p\/([^/]+)\/$/.exec(url.pathname) && /\/s\/[^/]+\/$/.exec(new URL(response.url()).pathname)
        if (snapshot) snapshots.set(url.pathname.split('/')[2], snapshot[0])
        await route.fulfill({ response })
      })
      const page = await context.newPage()
      page.setDefaultTimeout(8000)
      const writes = []
      const targets = []
      const opens = []
      page.on('request', request => {
        if (request.method() !== 'PATCH') return
        const body = JSON.parse(request.postData() ?? 'null')
        writes.push(body)
        if (body && 'progress' in body) targets.push(new URL(request.url()).pathname.split('/').pop())
        if (body?.opened) opens.push(new URL(request.url()).pathname.split('/').pop())
      })
      const progressWrites = () => writes.filter(body => body && 'progress' in body)
      const errors = []
      // WebKit reports a routed fetch that page.goto cuts off as an access-control failure; that is this harness, not the app.
      page.on('pageerror', error => { if (!error.message.endsWith('due to access control checks.')) errors.push(error.message) })
      const frameOf = async () => {
        const handle = await page.locator('.html-preview-frame iframe').elementHandle()
        return handle.contentFrame()
      }
      // Open a page in the reader from the library, so back leaves through the app and unmounts the frame.
      const open = async id => {
        await page.goto(`${APP}/pages`)
        await page.goto(`${APP}/pages/${id}`)
        await page.locator('.html-preview-frame iframe').waitFor()
      }
      const leave = async () => {
        const before = progressWrites().length
        await page.getByRole('button', { name: 'back to pages' }).click()
        await page.waitForURL(`${APP}/pages`)
        return before
      }
      const bar = () => page.locator('.page-reader-bar').boundingBox()

      await step(`${engine}: restore seeks the video 2 s back and scrolls to the section; leave stores the new place`, async () => {
        await fetch(`${api}/${ids.kit}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ progress: { media: { v: 4.2 }, section: 's3' } }) })
        await open(ids.kit)
        const frame = await frameOf()
        await frame.waitForFunction(() => document.getElementById('v').readyState >= 1 && Math.abs(document.getElementById('v').currentTime - 2.2) < 0.05)
        const seen = await frame.evaluate(() => ({ hash: location.hash, path: location.pathname, top: document.getElementById('s3').getBoundingClientRect().top, focus: document.activeElement?.tagName, paused: document.getElementById('v').paused }))
        assert.equal(seen.hash, '', 'the kit removes the #nm1. fragment')
        assert.equal(seen.path, `/p/${ids.kit}/`)
        assert.ok(Math.abs(seen.top) < 60, `section s3 at the top (${seen.top})`)
        assert.equal(seen.paused, true, 'no autoplay')
        assert.equal(seen.focus, 'BODY', 'restore focuses nothing')
        await frame.evaluate(() => { document.getElementById('v').currentTime = 3.7 })
        await frame.evaluate(() => document.getElementById('s2').scrollIntoView())
        await page.waitForTimeout(900)
        const before = await leave()
        await expectWrite(before, { media: { v: 3.7 }, section: 's2' })
        assert.deepEqual(await progress(ids.kit), { media: { v: 3.7 }, section: 's2' })
        await open(ids.kit)
        const again = await frameOf()
        await again.waitForFunction(() => Math.abs(document.getElementById('v').currentTime - 1.7) < 0.05)
        assert.ok(Math.abs(await again.evaluate(() => document.getElementById('s2').getBoundingClientRect().top)) < 60, 'reopen lands on s2')
        await leave()
      })

      async function expectWrite(before, expected) {
        const deadline = Date.now() + 5000
        while (progressWrites().length <= before && Date.now() < deadline) await page.waitForTimeout(100)
        assert.deepEqual(progressWrites().slice(before), [{ progress: expected }])
      }

      // WebKit fires the frame's load on an in-page # navigation: the kit must handle the TOC link without navigating.
      await step(`${engine}: a TOC click followed by a later section report is still stored`, async () => {
        await fetch(`${api}/${ids.kit}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ progress: { media: {}, section: null } }) })
        await open(ids.kit)
        const frame = await frameOf()
        await frame.locator('nav.toc a[href="#s2"]').click()
        await frame.waitForFunction(() => Math.abs(document.getElementById('s2').getBoundingClientRect().top) < 60)
        await page.waitForTimeout(300)
        const seen = await frame.evaluate(() => [location.hash, document.getElementById('s2').matches(':focus-visible')])
        // A keyboard activation (detail 0) moves focus to the target. WebKit does not focus links, so it gets .click().
        const s1 = frame.locator('nav.toc a[href="#s1"]')
        if (engine === 'chromium') { await s1.focus(); await page.keyboard.press('Enter') } else await s1.evaluate(link => link.click())
        await frame.waitForFunction(() => Math.abs(document.getElementById('s1').getBoundingClientRect().top) < 60)
        const keyed = await frame.evaluate(() => [location.hash, document.activeElement?.id, document.activeElement?.matches(':focus-visible')])
        await page.waitForTimeout(500)
        await frame.evaluate(() => document.getElementById('s3').scrollIntoView({ behavior: 'instant' }))
        await page.waitForTimeout(900)
        const before = await leave()
        await expectWrite(before, { media: {}, section: 's3' })
        assert.deepEqual(seen, ['', false], 'no fragment navigation; a pointer click shows no focus ring on the target')
        assert.deepEqual(keyed, ['', 's1', true], 'no fragment navigation; a keyboard activation moves focus to the target, with a ring')
      })

      // As after a native fragment navigation: Tab goes on from the target, with no ring and no scroll back to the link.
      await step(`${engine}: after a pointer click on an in-page link, Tab continues after the target with no ring`, async () => {
        await open(ids.kit)
        const frame = await frameOf()
        for (const [link, id] of [['nav.toc a[href="#s2"]', 's2'], ['#l-rel', 's3']]) {
          await frame.evaluate(() => scrollTo(0, 0))
          await frame.locator(link).click()
          await frame.waitForFunction(id => Math.abs(document.getElementById(id).getBoundingClientRect().top) < 60, id)
          const ring = await frame.evaluate(() => document.querySelector(':focus-visible')?.outerHTML ?? null)
          // WebKit moves focus to buttons only with Option+Tab (no full keyboard access in macOS defaults).
          await page.keyboard.press(engine === 'webkit' ? 'Alt+Tab' : 'Tab')
          const next = await frame.evaluate(id => [document.activeElement?.id, Math.abs(document.getElementById(id).getBoundingClientRect().top) < 60], id)
          assert.equal(ring, null, `${link}: no focus ring after a pointer click`)
          assert.deepEqual(next, [`b-${id}`, true], `${link}: Tab goes to the first control after the target and the page stays there`)
        }
        await leave()
      })

      // As native fragment navigation: closed details around the target open, and a native control keeps its Tab order.
      await step(`${engine}: a link into a closed details opens it and focuses the target in view`, async () => {
        await open(ids.kit)
        const frame = await frameOf()
        await frame.locator('#l-inside').click()
        // The kit's CSS scrolls smoothly: wait for the target to settle in view (on failure the assertion below reports).
        const inView = () => {
          const rect = document.getElementById('inside').getBoundingClientRect()
          return rect.height > 0 && rect.top >= 0 && rect.bottom <= innerHeight
        }
        await frame.waitForFunction(inView, null, { timeout: 3000 }).catch(() => {})
        const inside = [...await frame.evaluate(() => [document.getElementById('dt').open, document.activeElement?.id]), await frame.evaluate(inView)]
        await leave()
        assert.deepEqual(inside, [true, 'inside', true], 'the details opened and its target is in view with focus')
      })

      // As native fragment navigation: a text field shows its ring even after a pointer click; a link to a closed
      // details or to its summary leaves it closed (only details whose content holds the target open); a target that
      // cannot take focus keeps no tabindex the kit added.
      const clicks = async (...links) => {
        await open(ids.kit)
        const frame = await frameOf()
        for (const link of links) {
          await frame.locator(`#${link}`).click()
          await page.waitForTimeout(200)
        }
        return frame
      }
      await step(`${engine}: a pointer click on a link to a text field focuses it with its ring`, async () => {
        const frame = await clicks('l-field')
        const seen = await frame.evaluate(() => [document.activeElement?.id, document.activeElement?.matches(':focus-visible')])
        await leave()
        assert.deepEqual(seen, ['field', true], 'the field has focus and its ring')
      })
      await step(`${engine}: a link to a closed details or its summary leaves it closed; a nested summary opens only the outer details`, async () => {
        const frame = await clicks('l-dt2', 'l-sum')
        await frame.evaluate(() => { document.body.insertAdjacentHTML('beforeend', '<a id="l-sum4" href="#sum4">sum4</a>') })
        await frame.locator('#l-sum4').click()
        const opened = await frame.evaluate(() => ['dt2', 'dt3', 'dt4'].map(id => document.getElementById(id).open))
        await leave()
        assert.deepEqual(opened, [false, true, false], 'dt2 stays closed; dt3 holds the target in its content and opens; dt4 holds it in its summary')
      })
      await step(`${engine}: a link to a disabled or hidden target leaves no tabindex behind`, async () => {
        const frame = await clicks('l-dis', 'l-hid')
        const tabindex = await frame.evaluate(() => ['dis', 'hid'].map(id => document.getElementById(id).getAttribute('tabindex')))
        await leave()
        assert.deepEqual(tabindex, [null, null], 'no tabindex on the disabled button or the hidden element')
      })

      await step(`${engine}: a link to a button focuses it and keeps it in the Tab order`, async () => {
        await open(ids.kit)
        const frame = await frameOf()
        await frame.locator('#l-control').click()
        await frame.waitForFunction(() => Math.abs(document.getElementById('b-s2').getBoundingClientRect().top) < 60)
        const control = await frame.evaluate(() => [document.activeElement?.id, document.getElementById('b-s2').tabIndex])
        await leave()
        assert.deepEqual(control, ['b-s2', 0], 'the button has focus and stays in the Tab order')
      })

      // The kit adds no global names: a page's own script may use any of them, and both still run.
      await step(`${engine}: a page that declares the kit's old top-level names runs its own script and the kit`, async () => {
        const errorsBefore = errors.length
        await open(ids.globals)
        const frame = await frameOf()
        await page.waitForTimeout(500)
        const seen = await frame.evaluate(() => [document.documentElement.dataset.own, location.hash, document.querySelector('nav.toc [aria-current]')?.getAttribute('href') ?? null])
        await leave()
        assert.deepEqual(seen, ['1,1,1,function,function,1,1,1', '', '#s1'], 'the page script ran; the kit removed the #nm1. fragment and marked the TOC')
        assert.deepEqual(errors.slice(errorsBefore), [])
      })

      await step(`${engine}: #, #top, svg, xlink and bad-escape links do not navigate the frame; a later section report is still stored`, async () => {
        await fetch(`${api}/${ids.kit}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ progress: { media: {}, section: null } }) })
        await open(ids.kit)
        const frame = await frameOf()
        const where = () => frame.evaluate(() => `${location.href} ${history.length}`)
        let last = await where()
        const moved = []
        const at = (id) => frame.waitForFunction(id => id ? Math.abs(document.getElementById(id).getBoundingClientRect().top) < 60 : scrollY === 0, id)
        for (const [link, id] of [['l-bad', null], ['l-svg', 's2'], ['l-hash', null], ['l-rel', 's3'], ['l-top', null], ['l-area', 's2'], ['l-top', null], ['l-xlink', 's3']]) {
          await frame.locator(`#${link === 'l-area' ? 'l-map' : link}`).click({ position: { x: 5, y: 5 } })
          await at(id)
          if (last !== (last = await where())) moved.push(`${link}: ${last}`)
        }
        assert.deepEqual(moved, [], 'no frame URL or history change')
        await page.waitForTimeout(500)
        await frame.evaluate(() => document.getElementById('s2').scrollIntoView({ behavior: 'instant' }))
        await page.waitForTimeout(900)
        const before = await leave()
        await expectWrite(before, { media: {}, section: 's2' })
      })

      await step(`${engine}: a 30-toggle play/pause burst keeps the bridge alive and stores the last pause's time`, async () => {
        await fetch(`${api}/${ids.kit}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ progress: { media: {}, section: null } }) })
        await open(ids.kit)
        const frame = await frameOf()
        await frame.waitForFunction(() => document.getElementById('v').readyState >= 1)
        // All within the kit's 1 s window after the first pause, which is sent at once: only the trailing send can
        // carry the last pause's time.
        const burst = await frame.evaluate(async () => {
          const video = document.getElementById('v')
          const wait = ms => new Promise(resolve => setTimeout(resolve, ms))
          let count = 0
          video.addEventListener('pause', () => count++)
          const start = performance.now()
          await video.play()
          await wait(50)
          video.pause()
          const first = video.currentTime
          await video.play()
          await wait(300)
          for (let i = 0; i < 29; i++) {
            if (i) video.play().catch(() => {})
            video.pause()
            await wait(10)
          }
          return { count, first, paused: video.currentTime, elapsed: performance.now() - start }
        })
        assert.equal(burst.count, 30, 'the burst paused 30 times')
        // The reader stores tenths of a second.
        const tenths = t => Math.round(t * 10) / 10
        assert.ok(burst.elapsed < 950 && tenths(burst.paused) !== tenths(burst.first), `the burst ran inside the window and moved on (${JSON.stringify(burst)})`)
        await page.waitForTimeout(1500)
        const before = await leave()
        const deadline = Date.now() + 5000
        while (progressWrites().length <= before && Date.now() < deadline) await page.waitForTimeout(100)
        const [{ progress: stored }] = progressWrites().slice(before)
        assert.deepEqual(stored, { media: { v: tenths(burst.paused) }, section: null }, `the last pause is stored (paused ${burst.paused})`)
      })

      for (const [name, label] of [['navOther', 'navigates its frame to another token'], ['navReload', 'reloads its own token']]) {
        const before = { writes: 0 }
        await step(`${engine}: a page that ${label}: no restore reaches the new document`, async () => {
          await fetch(`${api}/${ids[name]}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ progress: { media: {}, section: 's1' } }) })
          before.writes = progressWrites().length
          await open(ids[name])
          const deadline = Date.now() + 6000
          let second
          while (!second && Date.now() < deadline) {
            await page.waitForTimeout(200)
            second = await (await frameOf())?.evaluate(() => document.documentElement.dataset.second).catch(() => undefined)
          }
          assert.ok(second, 'the second document loaded')
          assert.ok(!second.startsWith('#nm1.') && second.split('.').length === 2, `no restore in the second document (${second})`)
          await page.waitForTimeout(1200)
          await leave()
          const deadline2 = Date.now() + 5000
          while (progressWrites().length <= before.writes && Date.now() < deadline2) await page.waitForTimeout(100)
        })
        // C2: the reader's second-load kill. The second document's messages after its load carry the forwarded nonce.
        await step(`${engine}: ${name}: after the reader has seen the second frame load, every later message is dropped`, async () => {
          const sent = progressWrites().slice(before.writes)
          assert.ok(sent.length >= 1, 'the leave wrote progress')
          assert.ok(!JSON.stringify(sent).includes('copied') && !JSON.stringify(sent).includes('guessed') && !JSON.stringify(sent).includes('1.5'), JSON.stringify(sent))
          const stored = await progress(ids[name])
          // Before that load, a forwarded nonce can still reach the reader in some engines (the accepted residual).
          assert.ok(['first', 'forwarded'].includes(stored.section) && JSON.stringify(stored.media) === '{}', JSON.stringify(stored))
        })
        // C1: every write goes to the page the reader opened, whatever a message carries.
        if (name === 'navOther') await step(`${engine}: navOther: writes go only to the opened page; the other page's progress stays null`, async () => {
          assert.deepEqual([...new Set(targets.slice(before.writes))], [ids.navOther])
          assert.equal(await progress(ids.other), null)
        })
      }

      await step(`${engine}: a hostile page stores nothing and moves nothing in the app`, async () => {
        await open(ids.hostile)
        await page.locator('.page-reader-bar').waitFor()
        await page.getByRole('button', { name: 'back to pages' }).focus()
        const url = page.url(), box = await bar(), focus = await page.evaluate(() => document.activeElement?.outerHTML)
        await page.waitForTimeout(3000)
        assert.equal(page.url(), url)
        assert.deepEqual(await bar(), box)
        assert.equal(await page.evaluate(() => document.activeElement?.outerHTML), focus)
        assert.equal(await page.locator('body').evaluate(body => body.innerHTML.includes('flood') || body.innerHTML.includes('<img src=x')), false)
        await leave()
        await page.waitForTimeout(1500)
        assert.deepEqual(progressWrites().filter(body => JSON.stringify(body).includes('flood') || JSON.stringify(body).includes('after')), [])
        assert.equal(await progress(ids.hostile), null)
      })

      await step(`${engine}: a page without the kit stays silent`, async () => {
        const before = progressWrites().length
        await open(ids.plain)
        await page.waitForTimeout(1500)
        await leave()
        await page.waitForTimeout(1500)
        assert.equal(progressWrites().length, before)
        assert.equal(await progress(ids.plain), null)
      })
      // A series step keeps focus on the step control used, so Enter steps again and never lands on back to pages. At
      // the series' end focus stays on the inert `last part` in next's place: one more Enter does not step back.
      await step(`${engine}: Enter on a series step keeps focus on a step control, so Enter steps again`, async () => {
        const focusAfter = async (id, expected) => {
          await page.waitForURL(`${APP}/pages/${id}`)
          const deadline = Date.now() + 3000
          let label
          while ((label = await page.evaluate(() => document.activeElement?.getAttribute('aria-label'))) !== expected && Date.now() < deadline) await page.waitForTimeout(100)
          assert.equal(label, expected, `focus after the step to ${id}`)
        }
        await open(parts[0])
        await page.getByRole('link', { name: 'next part: part2' }).focus()
        await page.keyboard.press('Enter')
        await focusAfter(parts[1], 'next part: part3')
        await page.keyboard.press('Enter')
        await focusAfter(parts[2], 'last part')
        await page.keyboard.press('Enter')
        await page.waitForTimeout(500)
        await focusAfter(parts[2], 'last part')
        await leave()
      })
      // The reader skips an open within a minute of the last (a reload), but a series step back is a new open, so
      // Continue shows the part being read.
      await step(`${engine}: a series step back to a part opened a moment ago records an open`, async () => {
        await open(parts[0])
        await page.getByRole('link', { name: 'next part: part2' }).click()
        await page.waitForURL(`${APP}/pages/${parts[1]}`)
        const before = opens.filter(id => id === parts[0]).length
        await page.getByRole('link', { name: 'previous part: part1' }).click()
        await page.waitForURL(`${APP}/pages/${parts[0]}`)
        const deadline = Date.now() + 3000
        while (opens.filter(id => id === parts[0]).length === before && Date.now() < deadline) await page.waitForTimeout(100)
        assert.equal(opens.filter(id => id === parts[0]).length, before + 1, 'the step back to part 1 wrote opened')
        await leave()
      })
      // On a phone the shelf shows one series; expanded, it stays expanded after opening a series from it and going back.
      await step(`${engine}: the expanded series shelf stays expanded after opening a series and going back`, async () => {
        await page.setViewportSize({ width: 390, height: 844 })
        const shown = () => page.locator('.pages-series li').evaluateAll(items => items.filter(item => item.checkVisibility()).length)
        await page.goto(`${APP}/pages`)
        await page.locator('.pages-series li').first().waitFor()
        const collapsed = await shown()
        await page.locator('.pages-series-more').click()
        await page.locator('.pages-series li').nth(1).locator('a').click()
        await page.locator('.html-preview-frame iframe').waitFor()
        await leave()
        await page.locator('.pages-series li').first().waitFor()
        const after = [await shown(), await page.locator('.pages-series-more').getAttribute('aria-expanded')]
        await page.locator('.pages-series-more').click()
        await page.setViewportSize({ width: 1440, height: 900 })
        assert.equal(collapsed, 1, 'one series shows on a phone')
        assert.deepEqual(after, [2, 'true'], 'back from the reader, the shelf is still expanded')
      })
      await step(`${engine}: a frame's fragment survives a 302 without one, as /p/ -> /s/ needs`, async () => {
        await page.goto(`${redirects}/host`)
        const frame = await (await page.locator('iframe').elementHandle()).contentFrame()
        await frame.waitForURL(/\/s\/token\//)
        assert.equal(await frame.evaluate(() => location.hash), '#nm1.AAAAAAAAAAAAAAAAAAAAAA.e30')
      })
      await step(`${engine}: no page errors in the app`, async () => assert.deepEqual(errors, []))
      await context.close()
    } finally {
      await browser.close()
    }
  }
} finally {
  redirectServer.close()
  stopStack()
  // The stack may have exited already: its exit event would never come again.
  if (stack.exitCode === null && stack.signalCode === null) await new Promise(resolve => stack.once('exit', resolve))
}
console.log(failures ? `${failures} failed` : 'all passed')
process.exit(failures ? 1 : 0)
