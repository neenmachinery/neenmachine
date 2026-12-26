// Focused browser regression suite for NM-142 and NM-187 (artifacts Finder timing, focus, placement, search, press hold).
// Run after `bun run build`:
//   node web/check/artifact-finder-timing.mjs [preview-url]
// Env filters: ENGINES=<regex>, CASES=<regex>, SHOTS_DIR=<dir>
import assert from 'node:assert/strict'
import { mkdir } from 'node:fs/promises'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { preview } from 'vite'

const { chromium, webkit } = (await import(process.env.PLAYWRIGHT ?? 'playwright')).default
const engineFilter = process.env.ENGINES ? new RegExp(process.env.ENGINES) : null
const caseFilter = process.env.CASES ? new RegExp(process.env.CASES) : null
const shotsDir = process.env.SHOTS_DIR || ''

const server = process.argv[2]
  ? null
  : await preview({ root: fileURLToPath(new URL('..', import.meta.url)), preview: { host: '127.0.0.1', port: 0, strictPort: true } })
const base = process.argv[2] ?? `http://127.0.0.1:${server.httpServer.address().port}`

const created_at = '2026-12-22T12:00:00Z'
const makeFolder = (id, name, parent_id = null) => ({ id, name, parent_id, created_at })
const makeFile = (id, name, folder_id = null) => ({
  id, name, kind: 'text', mime: 'text/plain', size: 12, sha256: '0'.repeat(64), created_at, folder_id,
  raw_url: `/artifacts/api/files/${id}/raw`, download_url: `/artifacts/api/files/${id}/raw?download=1`,
})

function buildTree() {
  const folders = [
    makeFolder('alpha', 'alpha'),
    makeFolder('beta', 'beta'),
    makeFolder('reports', 'reports'),
    makeFolder('alpha-sub', 'alpha-sub', 'alpha'),
    makeFolder('empty-folder', 'empty-folder', 'alpha'),
    makeFolder('alpha-report-dir', 'alpha-report-dir', 'alpha'),
    makeFolder('deep-report-dir', 'deep-report-dir', 'alpha-sub'),
    // Deep hierarchy for loading-column burst sequence: scratch > machine > achilles > lanes > INDEX.md
    makeFolder('scratch', 'scratch'),
    makeFolder('machine', 'machine', 'scratch'),
    makeFolder('achilles', 'achilles', 'machine'),
    makeFolder('lanes', 'lanes', 'achilles'),
    // Long root list for Back/breadcrumb placement checks
    ...Array.from({ length: 40 }, (_, i) => makeFolder(`f${String(i).padStart(2, '0')}`, `folder ${String(i).padStart(2, '0')}`)),
    makeFolder('f35-child', 'folder 35 child', 'f35'),
  ]
  const files = [
    makeFile('notes-root', 'notes.txt', null),
    makeFile('report-root', 'report-root.txt', null),
    makeFile('alpha-01', 'alpha-01.txt', 'alpha'),
    makeFile('report-alpha', 'report-alpha.txt', 'alpha'),
    makeFile('deep-1', 'deep-1.txt', 'alpha-sub'),
    makeFile('report-deep', 'report-deep.txt', 'alpha-sub'),
    makeFile('beta-1', 'beta-1.txt', 'beta'),
    makeFile('report-a', 'report-a.txt', 'reports'),
    makeFile('index-md', 'INDEX.md', 'lanes'),
    makeFile('f35-file', 'f35-file.txt', 'f35'),
    makeFile('f35-child-file', 'f35-child-file.txt', 'f35-child'),
  ]
  return { folders, files }
}

function folderPathOf(folders, id) {
  const out = []
  let cur = id
  while (cur) {
    const f = folders.find((row) => row.id === cur)
    if (!f) break
    out.unshift({ id: f.id, name: f.name })
    cur = f.parent_id
  }
  return out
}

function installArtifactsApi(context, state) {
  return context.route('**/api/**', async (route) => {
    const req = route.request()
    const url = new URL(req.url())
    const method = req.method()
    const { pathname, searchParams } = url

    if (state.onRequest) await state.onRequest({ method, pathname, searchParams })

    if (method === 'POST' && pathname === '/artifacts/api/folders') {
      const { name, parent_id } = req.postDataJSON()
      const created = makeFolder(`made-${state.tree.folders.length}`, name, parent_id ?? null)
      state.tree.folders.push(created)
      return route.fulfill({ status: 201, json: created })
    }
    if (method === 'PATCH' && pathname.startsWith('/artifacts/api/folders/')) {
      const id = pathname.split('/').pop()
      const target = state.tree.folders.find((f) => f.id === id)
      if (!target) return route.fulfill({ status: 404, json: { detail: 'Folder not found' } })
      const body = req.postDataJSON()
      if (typeof body.name === 'string') target.name = body.name
      return route.fulfill({ json: target })
    }
    if (!['GET', 'HEAD'].includes(method)) return route.abort()

    if (state.delayMs > 0 && pathname === '/artifacts/api/files') {
      await new Promise((resolve) => setTimeout(resolve, state.delayMs))
    }

    if (pathname.endsWith('/raw')) {
      return route.fulfill({ body: 'sample content\n', contentType: 'text/plain' })
    }
    if (pathname === '/artifacts/api/limits') {
      return route.fulfill({ json: { max_bytes: 1_048_576 } })
    }
    if (pathname.startsWith('/artifacts/api/files/')) {
      const id = pathname.split('/').pop()
      const file = state.tree.files.find((f) => f.id === id)
      if (!file) return route.fulfill({ status: 404, json: { detail: 'Artifact not found' } })
      return route.fulfill({ json: file })
    }
    if (pathname === '/artifacts/api/files') {
      const folder = searchParams.get('folder') || null
      const q = (searchParams.get('q') ?? '').toLowerCase()
      const everywhere = searchParams.get('everywhere') === '1'
      const path = folderPathOf(state.tree.folders, folder)
      if (folder && !path.length) return route.fulfill({ status: 404, json: { detail: 'Folder not found' } })

      let matchedFolders
      if (!q) {
        matchedFolders = everywhere ? [] : state.tree.folders.filter((f) => f.parent_id === folder)
      } else if (everywhere) {
        matchedFolders = state.tree.folders
          .filter((f) => f.name.toLowerCase().includes(q))
          .map((f) => ({ ...f, folder_path: folderPathOf(state.tree.folders, f.parent_id) }))
      } else {
        matchedFolders = state.tree.folders.filter((f) => f.parent_id === folder && f.name.toLowerCase().includes(q))
      }

      let matchedFiles = state.tree.files.filter((f) => (everywhere ? true : f.folder_id === folder))
      if (q) matchedFiles = matchedFiles.filter((f) => f.name.toLowerCase().includes(q))
      if (everywhere) {
        matchedFiles = matchedFiles.map((f) => ({ ...f, folder_path: folderPathOf(state.tree.folders, f.folder_id) }))
      }

      return route.fulfill({
        json: {
          path,
          folders: matchedFolders,
          folder_total: matchedFolders.length,
          items: matchedFiles,
          total: matchedFiles.length,
          limit: 50,
          offset: 0,
        },
      })
    }
    return route.fulfill({ json: { services: [] } })
  })
}

async function openFilterSearch(page) {
  const dialog = page.getByRole('dialog', { name: 'filter artifacts' })
  if (!await dialog.isVisible()) await page.getByRole('button', { name: /^filters/ }).click()
  await dialog.waitFor({ state: 'visible' })
  const box = dialog.getByRole('searchbox')
  await box.waitFor({ state: 'visible' })
  return { dialog, box }
}

async function closeFilterSearch(page, keyboard = true) {
  const dialog = page.getByRole('dialog', { name: 'filter artifacts' })
  if (!await dialog.isVisible()) return
  const done = dialog.getByRole('button', { name: 'done', exact: true })
  if (keyboard) await done.press('Enter')
  else await done.click()
  await dialog.waitFor({ state: 'hidden' })
}

const results = []
const failures = []

if (shotsDir) await mkdir(shotsDir, { recursive: true })

try {
  for (const engine of [chromium, webkit]) {
    if (engineFilter && !engineFilter.test(engine.name())) continue
    const browser = await engine.launch()
    try {
      const cases = [
        // 1. NM-142: immediate first printable key after opening new-folder popup (keyboard, click, touch tap).
        ['1. NM-142 new-folder immediate first key (keyboard + pointer + touch)', async () => {
          for (const mode of ['keyboard', 'pointer', 'touch']) {
            const touch = mode === 'touch'
            const context = await browser.newContext({
              viewport: touch ? { width: 390, height: 844 } : { width: 1440, height: 900 },
              hasTouch: touch,
              isMobile: touch,
              serviceWorkers: 'block',
            })
            context.setDefaultTimeout(5000)
            const state = { tree: buildTree(), delayMs: 0 }
            await installArtifactsApi(context, state)
            try {
              const page = await context.newPage()
              await page.goto(`${base}/artifacts`)
              await page.getByText('alpha', { exact: true }).first().waitFor()
              const trigger = page.getByRole('button', { name: 'new folder', exact: true })
              const dialog = page.getByRole('dialog', { name: 'new folder', exact: true })
              const input = dialog.getByRole('textbox', { name: 'folder name' })

              // Observe the exact synchronous activeElement when #new-folder-name mounts into the DOM
              // (before any async Base UI initialFocus task can run).
              await page.evaluate(() => {
                window.__newFolderMountFocus = null
                const obs = new MutationObserver(() => {
                  const el = document.getElementById('new-folder-name')
                  if (el) {
                    window.__newFolderMountFocus = document.activeElement?.id || document.activeElement?.tagName || null
                    obs.disconnect()
                  }
                })
                obs.observe(document.body, { childList: true, subtree: true })
              })

              // Open and immediately type without waiting for Base UI's async focus transfer.
              if (mode === 'keyboard') {
                await trigger.focus()
                await trigger.press('Enter')
              } else if (mode === 'pointer') {
                await trigger.click()
              } else {
                await trigger.tap()
              }
              await dialog.waitFor({ state: 'visible' })
              await page.keyboard.press('a')
              await page.keyboard.type('bcdef', { delay: 10 })
              const mountFocus = await page.evaluate(() => window.__newFolderMountFocus)
              assert.equal(mountFocus, 'new-folder-name', `${engine.name()} ${mode}: new-folder input was not focused synchronously on mount (got ${mountFocus})`)
              assert.equal(await input.inputValue(), 'abcdef', `${engine.name()} ${mode}: first printable key after new-folder open was dropped`)
            } finally {
              await context.close()
            }
          }
        }],

        // 2. NM-187 m1: unwritten search text is flushed onto the left entry on folder open and returns on Back.
        ['2. NM-187 m1 pending query + folder open + Back (desktop Finder + phone list)', async () => {
          for (const touch of [false, true]) {
            const context = await browser.newContext({
              viewport: touch ? { width: 390, height: 844 } : { width: 1440, height: 900 },
              hasTouch: touch,
              isMobile: touch,
              serviceWorkers: 'block',
            })
            context.setDefaultTimeout(5000)
            const state = { tree: buildTree(), delayMs: 0 }
            await installArtifactsApi(context, state)
            try {
              const page = await context.newPage()
              await page.emulateMedia({ reducedMotion: 'reduce' })
              await page.goto(`${base}/artifacts`)
              await page.getByText('beta', { exact: true }).first().waitFor()
              const { box } = await openFilterSearch(page)
              await box.fill('report')
              // Confirm q is still unwritten before opening folder.
              assert.equal(new URL(page.url()).searchParams.get('q'), null, `${engine.name()} ${touch ? '390' : '1440'}: q already written before folder open`)
              await closeFilterSearch(page, !touch)
              assert.equal(new URL(page.url()).searchParams.get('q'), null, `${engine.name()} ${touch ? '390' : '1440'}: q already written after closing filter`)

              const betaRow = touch
                ? page.locator('.list-column a[data-id="folder-beta"]')
                : page.getByRole('listbox', { name: 'artifacts', exact: true }).getByRole('option', { name: 'beta', exact: true })
              await betaRow.click()
              await page.waitForURL((url) => url.search === '?folder=beta')
              await page.getByText('beta-1.txt', { exact: true }).first().waitFor()
              const destBox = (await openFilterSearch(page)).box
              assert.equal(await destBox.inputValue(), '', `${engine.name()} ${touch ? '390' : '1440'}: destination folder must clear search box`)
              await closeFilterSearch(page, !touch)

              await page.goBack()
              await page.waitForURL((url) => url.pathname === '/artifacts' && url.searchParams.get('folder') !== 'beta')
              assert.equal(new URL(page.url()).searchParams.get('q'), 'report', `${engine.name()} ${touch ? '390' : '1440'}: Back must restore flushed q=report on left entry (got ${new URL(page.url()).search || '(empty)'})`)
              const backBox = (await openFilterSearch(page)).box
              assert.equal(await backBox.inputValue(), 'report', `${engine.name()} ${touch ? '390' : '1440'}: Back must restore typed search text`)
            } finally {
              await context.close()
            }
          }
        }],

        // 3. NM-187 m3: non-navigation keys and file Down inside the 250 ms window never strand focus on body.
        ['3. NM-187 m3 pending search Finder->list focus handoff (left, right, enter+esc, file-down, backspace)', async () => {
          const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
          context.setDefaultTimeout(5000)
          const state = { tree: buildTree(), delayMs: 0 }
          await installArtifactsApi(context, state)
          try {
            const page = await context.newPage()
            await page.emulateMedia({ reducedMotion: 'reduce' })
            const describeActive = () => page.evaluate(() => {
              const el = document.activeElement
              return {
                tag: el?.tagName ?? null,
                inList: Boolean(el?.closest('.list-column')),
                inSearch: Boolean(el?.closest('[role="search"]')),
                dataId: el?.getAttribute('data-id') ?? null,
              }
            })

            for (const kind of ['left-focus', 'right-focus', 'enter-escape', 'down-file', 'backspace']) {
              state.delayMs = 0
              if (kind === 'down-file') {
                await page.goto(`${base}/artifacts?folder=reports`)
                const reportsCol = page.getByRole('listbox', { name: 'reports', exact: true })
                await reportsCol.getByRole('option', { name: /report-a\.txt/ }).waitFor()
                const { box } = await openFilterSearch(page)
                await box.fill('report')
                await closeFilterSearch(page, true)
                assert.equal(new URL(page.url()).searchParams.get('q'), null, `${engine.name()} ${kind}: q committed before key`)
                await reportsCol.focus()
                await page.keyboard.press('ArrowDown')
              } else {
                await page.goto(`${base}/artifacts?folder=alpha-sub`)
                const alphaCol = page.getByRole('listbox', { name: 'alpha', exact: true })
                const subCol = page.getByRole('listbox', { name: 'alpha-sub', exact: true })
                await subCol.getByRole('option', { name: /deep-1\.txt/ }).waitFor()

                // Type pending search, close disclosure immediately (< 250 ms), focus Finder column, press key.
                const { box } = await openFilterSearch(page)
                await box.fill('report')
                await closeFilterSearch(page, true)
                assert.equal(new URL(page.url()).searchParams.get('q'), null, `${engine.name()} ${kind}: q committed before key`)

                if (kind === 'left-focus') {
                  await subCol.focus()
                  await page.keyboard.press('ArrowLeft')
                } else if (kind === 'right-focus') {
                  await alphaCol.focus()
                  await page.keyboard.press('ArrowRight')
                } else if (kind === 'enter-escape') {
                  await alphaCol.focus()
                  await page.keyboard.press('Enter')
                  const dlg = page.getByRole('dialog', { name: 'rename alpha-sub', exact: true })
                  await dlg.waitFor({ state: 'visible' })
                  // Wait for the 250 ms search to commit underneath the open dialog.
                  await page.waitForURL((url) => url.searchParams.get('q') === 'report')
                  await page.locator('.list-column').waitFor({ state: 'visible' })
                  // Focus must stay inside the dialog while it is open.
                  assert.equal(await page.evaluate(() => Boolean(document.activeElement?.closest('.dialog[data-open]'))), true, `${engine.name()} enter-escape: dialog lost focus on query commit`)
                  await page.keyboard.press('Escape')
                  await dlg.waitFor({ state: 'detached' })
                } else if (kind === 'backspace') {
                  await subCol.focus()
                  await page.keyboard.press('Backspace')
                }
              }

              await page.waitForURL((url) => url.searchParams.get('q') === 'report')
              await page.locator('.list-column').waitFor({ state: 'visible' })
              await page.locator('.list-column a[data-id]').first().waitFor({ state: 'visible' })
              await page.waitForTimeout(50)
              const active = await describeActive()
              assert.notEqual(active.tag, 'BODY', `${engine.name()} ${kind}: focus stranded on body (${JSON.stringify(active)})`)
              assert.equal(active.inList, true, `${engine.name()} ${kind}: focus must be inside result list (${JSON.stringify(active)})`)
              assert.equal(active.inSearch, false, `${engine.name()} ${kind}: focus must not jump to search field`)
              if (kind === 'down-file') {
                assert.equal(active.dataId, 'report-a', `${engine.name()} down-file: surviving file row should keep focus (${JSON.stringify(active)})`)
              }
            }
          } finally {
            await context.close()
          }
        }],

        // 4. Loading-column queued vertical keys: slow reference vs 90 ms burst under +220 ms delay.
        ['4. loading columns: slow reference vs 90 ms burst under +220 ms delay + repeat/Back safety', async () => {
          const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
          context.setDefaultTimeout(8000)
          const state = { tree: buildTree(), delayMs: 220 }
          await installArtifactsApi(context, state)
          try {
            const page = await context.newPage()
            const runSequence = async (gapMs, waitForColumns) => {
              await page.goto(`${base}/artifacts?folder=scratch`)
              const scratchCol = page.getByRole('listbox', { name: 'scratch', exact: true })
              await scratchCol.getByRole('option', { name: 'machine', exact: true }).waitFor()
              await scratchCol.focus()
              const steps = [
                ['ArrowDown', 'machine'],
                ['ArrowRight', null],
                ['ArrowDown', 'achilles'],
                ['ArrowRight', null],
                ['ArrowDown', 'lanes'],
                ['ArrowRight', null],
                ['ArrowDown', null],
              ]
              for (const [key, expectCol] of steps) {
                await page.keyboard.press(key)
                if (waitForColumns && expectCol) {
                  await page.getByRole('listbox', { name: expectCol, exact: true }).getByRole('option').first().waitFor()
                } else {
                  await page.waitForTimeout(gapMs)
                }
              }
              await page.waitForURL((url) => url.search === '?folder=lanes&id=index-md', { timeout: 3000 }).catch(() => {})
              await page.waitForTimeout(400)
              return {
                search: new URL(page.url()).search,
                crumbs: await page.locator('.finder-path .finder-crumb a').allTextContents(),
              }
            }

            const slow = await runSequence(100, true)
            assert.equal(slow.search, '?folder=lanes&id=index-md', `${engine.name()} slow: unexpected URL ${slow.search}`)
            const quick = await runSequence(90, false)
            assert.deepEqual(quick, slow, `${engine.name()} 90ms burst under +220ms must match slow reference`)

            // Repeat safety: repeated vertical keydowns while a column is loading must not enqueue or replay.
            let releaseMachine = () => {}
            let markMachineRequested = () => {}
            const machineRequested = new Promise((resolve) => { markMachineRequested = resolve })
            const machineGate = new Promise((resolve) => { releaseMachine = resolve })
            state.onRequest = async ({ method, pathname, searchParams }) => {
              if (method === 'GET' && pathname === '/artifacts/api/files' && searchParams.get('folder') === 'machine') {
                markMachineRequested()
                await machineGate
              }
            }
            try {
              await page.goto(`${base}/artifacts?folder=scratch`)
              const repeatScratchCol = page.getByRole('listbox', { name: 'scratch', exact: true })
              await repeatScratchCol.getByRole('option', { name: 'machine', exact: true }).waitFor()
              await repeatScratchCol.getByRole('option', { name: 'machine', exact: true }).click()
              await page.waitForURL((url) => url.search === '?folder=machine')
              const machineCol = page.getByRole('listbox', { name: 'machine', exact: true })
              await machineCol.waitFor({ state: 'visible' })
              let requestDeadline
              await Promise.race([
                machineRequested,
                new Promise((_, reject) => {
                  requestDeadline = setTimeout(() => {
                    reject(new Error(`${engine.name()} case 4 repeat safety: timed out after 10s waiting for GET /artifacts/api/files?folder=machine`))
                  }, 10_000)
                }),
              ]).finally(() => clearTimeout(requestDeadline))
              assert.equal(
                await page.locator('.finder-col', { has: machineCol }).getByRole('status').innerText(),
                'loading…',
                `${engine.name()}: machine column must be loading before repeated vertical keydowns`,
              )
              await page.keyboard.press('ArrowRight')
              assert.equal(
                await page.evaluate(() => document.activeElement?.getAttribute('aria-label')),
                'machine',
                `${engine.name()}: ArrowRight must focus loading machine column`,
              )
              const repeatPrevented = await page.evaluate(() => {
                const active = document.activeElement
                if (!active) return []
                return ['ArrowDown', 'ArrowDown', 'ArrowUp', 'Home', 'End'].map((key) => {
                  const event = new KeyboardEvent('keydown', { key, repeat: true, bubbles: true, cancelable: true })
                  active.dispatchEvent(event)
                  return event.defaultPrevented
                })
              })
              assert.deepEqual(
                repeatPrevented,
                [true, true, true, true, true],
                `${engine.name()}: repeated vertical keys on loading column should prevent default without enqueueing`,
              )
              state.onRequest = null
              releaseMachine()
              const achillesOption = machineCol.getByRole('option', { name: 'achilles', exact: true })
              await achillesOption.waitFor({ state: 'visible' })
              await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))))
              await page.waitForTimeout(300)
              assert.equal(
                new URL(page.url()).search,
                '?folder=machine',
                `${engine.name()}: repeated vertical keydown while loading must not enqueue or replay`,
              )
              assert.equal(
                await machineCol.getAttribute('aria-activedescendant'),
                null,
                `${engine.name()}: repeated vertical keydown while loading must not select a row`,
              )
              assert.equal(
                await achillesOption.getAttribute('aria-selected'),
                'false',
                `${engine.name()}: achilles must remain unselected after repeated vertical keydowns`,
              )
            } finally {
              state.onRequest = null
              releaseMachine()
            }

            // Back safety: Back while a loading column has a queued key must not replay on the previous entry.
            await page.goto(`${base}/artifacts?folder=scratch`)
            const scratchCol = page.getByRole('listbox', { name: 'scratch', exact: true })
            await scratchCol.getByRole('option', { name: 'machine', exact: true }).waitFor()
            // Click pushes ?folder=machine onto ?folder=scratch (ArrowDown replaces the entry).
            await scratchCol.getByRole('option', { name: 'machine', exact: true }).click()
            await page.waitForURL((url) => url.search === '?folder=machine')
            await page.keyboard.press('ArrowRight')
            await page.keyboard.press('ArrowDown')
            await page.goBack()
            await page.waitForURL((url) => url.search === '?folder=scratch')
            await page.waitForTimeout(500)
            assert.equal(new URL(page.url()).search, '?folder=scratch', `${engine.name()}: Back cleared queued loading key`)
          } finally {
            await context.close()
          }
        }],

        // 5. Long root column: Back and breadcrumb keep full target row visible without half-row clipping.
        ['5. long root column Back + breadcrumb placement (full target visible, no opposite-edge clipping)', async () => {
          const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
          context.setDefaultTimeout(5000)
          const state = { tree: buildTree(), delayMs: 0 }
          await installArtifactsApi(context, state)
          try {
            const page = await context.newPage()
            const rootCol = page.getByRole('listbox', { name: 'artifacts', exact: true })
            const inspectPlacement = () => rootCol.evaluate((node) => {
              const style = getComputedStyle(node)
              const padTop = parseFloat(style.paddingTop) || 0
              const padBottom = parseFloat(style.paddingBottom) || 0
              const box = node.getBoundingClientRect()
              const viewTop = box.top + padTop
              const viewBottom = box.bottom - padBottom
              const active = document.getElementById(node.getAttribute('aria-activedescendant'))
              const row = active?.getBoundingClientRect()
              const options = [...node.querySelectorAll('[role="option"]')].map((el) => ({
                name: el.textContent,
                top: el.getBoundingClientRect().top,
                bottom: el.getBoundingClientRect().bottom,
              }))
              const topMost = options.find((o) => o.bottom > box.top + 1)
              return {
                scrollTop: node.scrollTop,
                selected: active?.textContent ?? null,
                fullyVisible: Boolean(row && row.top >= viewTop - 0.5 && row.bottom <= viewBottom + 0.5),
                topClipPx: topMost ? Math.max(0, Math.round(box.top - topMost.top)) : 0,
                rowTop: row ? Math.round(row.top) : null,
                rowBottom: row ? Math.round(row.bottom) : null,
                viewTop: Math.round(viewTop),
                viewBottom: Math.round(viewBottom),
              }
            })

            // Breadcrumb from search into target near bottom (folder 35)
            await page.goto(`${base}/artifacts?folder=f35&q=f35`)
            await page.locator('.list-column a[data-id="f35-file"]').waitFor()
            await page.locator('.crumbs a', { hasText: 'folder 35' }).click()
            await page.waitForURL((url) => url.search === '?folder=f35')
            await rootCol.getByRole('option', { name: 'folder 35', selected: true }).waitFor()
            const afterCrumb = await inspectPlacement()
            assert.equal(afterCrumb.fullyVisible, true, `${engine.name()} breadcrumb: target row not fully inside padded viewport (${JSON.stringify(afterCrumb)})`)
            assert.ok(afterCrumb.topClipPx <= 1, `${engine.name()} breadcrumb: top row clipped by ${afterCrumb.topClipPx}px (${JSON.stringify(afterCrumb)})`)

            // Push into child folder, scroll away slightly? No: Back returns to f35 with full visibility.
            const f35Col = page.getByRole('listbox', { name: 'folder 35', exact: true })
            await f35Col.getByRole('option', { name: 'folder 35 child', exact: true }).click()
            await page.waitForURL((url) => url.search === '?folder=f35-child')
            await page.goBack()
            await page.waitForURL((url) => url.search === '?folder=f35')
            await rootCol.getByRole('option', { name: 'folder 35', selected: true }).waitFor()
            const afterBack = await inspectPlacement()
            assert.equal(afterBack.fullyVisible, true, `${engine.name()} Back: target row not fully inside padded viewport (${JSON.stringify(afterBack)})`)
            assert.ok(afterBack.topClipPx <= 1, `${engine.name()} Back: top row clipped by ${afterBack.topClipPx}px (${JSON.stringify(afterBack)})`)

            // Already-visible selection near top must not recenter.
            await page.goto(`${base}/artifacts?folder=alpha`)
            await rootCol.getByRole('option', { name: 'alpha', selected: true }).waitFor()
            const nearTop = await inspectPlacement()
            assert.equal(nearTop.scrollTop, 0, `${engine.name()} already-visible row recentered (scrollTop=${nearTop.scrollTop})`)
          } finally {
            await context.close()
          }
        }],

        // 6. Folder-name search: local + everywhere, path copy, counts, open folder + Back restores query.
        ['6. folder-name search (local + everywhere, path copy, counts, open + Back)', async () => {
          const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
          context.setDefaultTimeout(5000)
          const state = { tree: buildTree(), delayMs: 0 }
          await installArtifactsApi(context, state)
          try {
            const page = await context.newPage()
            // Local search inside alpha for "report": finds folder alpha-report-dir + file report-alpha.txt, not beta.
            await page.goto(`${base}/artifacts?folder=alpha&q=report&everywhere=0`)
            await page.locator('.list-column a[data-id="report-alpha"]').waitFor()
            assert.equal(await page.locator('.list-column a[data-id="folder-alpha-report-dir"]').count(), 1, `${engine.name()} local search missing matching folder alpha-report-dir`)
            assert.equal(await page.locator('.list-column a[data-id="folder-empty-folder"]').count(), 0, `${engine.name()} local search included nonmatching folder`)
            const localOverview = await page.locator('.artifact-overview').innerText()
            assert.match(localOverview, /1 folder match · 1 file match/, `${engine.name()} local overview count mismatch: ${localOverview}`)

            // Everywhere search for "report": finds folders at every depth with path copy.
            await page.goto(`${base}/artifacts?folder=alpha&q=report&everywhere=1`)
            const deepFolderRow = page.locator('.list-column li.row', { has: page.locator('a[data-id="folder-deep-report-dir"]') })
            await deepFolderRow.waitFor()
            assert.match(await deepFolderRow.innerText(), /alpha \/ alpha-sub/, `${engine.name()} everywhere folder row missing parent path copy`)
            const rootFolderRow = page.locator('.list-column li.row', { has: page.locator('a[data-id="folder-reports"]') })
            await rootFolderRow.waitFor()
            assert.match(await rootFolderRow.innerText(), /artifacts/, `${engine.name()} everywhere root folder row missing artifacts path copy`)
            const globalOverview = await page.locator('.artifact-overview').innerText()
            assert.match(globalOverview, /3 folder matches · 4 file matches/, `${engine.name()} everywhere overview count mismatch: ${globalOverview}`)

            if (shotsDir && engine.name() === 'chromium') {
              await page.screenshot({ path: join(shotsDir, 'desktop-folder-search-light.png') })
            }

            // Open matching folder result -> clears q -> Back restores q.
            await page.locator('.list-column a[data-id="folder-deep-report-dir"]').click()
            await page.waitForURL((url) => url.search === '?folder=deep-report-dir')
            await page.goBack()
            await page.waitForURL((url) => url.searchParams.get('q') === 'report' && url.searchParams.get('everywhere') === '1')
            await page.locator('.list-column a[data-id="folder-deep-report-dir"]').waitFor()
          } finally {
            await context.close()
          }
        }],

        // 7. Controlled tap race on 390 touch (and desktop Finder): pointerdown before commit -> await commit -> pointerup/click -> opens once.
        ['7. controlled tap race on folder row across search commit (390 touch + 1440 desktop + cancel)', async () => {
          for (const touch of [true, false]) {
            const context = await browser.newContext({
              viewport: touch ? { width: 390, height: 844 } : { width: 1440, height: 900 },
              hasTouch: touch,
              isMobile: touch,
              serviceWorkers: 'block',
            })
            context.setDefaultTimeout(5000)
            const state = { tree: buildTree(), delayMs: 0 }
            await installArtifactsApi(context, state)
            try {
              const page = await context.newPage()
              await page.emulateMedia({ reducedMotion: 'reduce' })
              await page.goto(`${base}/artifacts`)
              const betaRow = touch
                ? page.locator('.list-column a[data-id="folder-beta"]')
                : page.getByRole('listbox', { name: 'artifacts', exact: true }).getByRole('option', { name: 'beta', exact: true })
              await betaRow.waitFor({ state: 'visible' })
              const entriesBefore = await page.evaluate(() => history.length)

              // Type nonmatching query "report" and close disclosure before 250 ms.
              const { box } = await openFilterSearch(page)
              await box.fill('report')
              await closeFilterSearch(page, true)
              assert.equal(new URL(page.url()).searchParams.get('q'), null, `${engine.name()} ${touch ? '390' : '1440'}: q committed too early`)

              const rectBefore = await betaRow.boundingBox()
              assert.ok(rectBefore, `${engine.name()} ${touch ? '390' : '1440'}: beta row missing before pointerdown`)
              const cx = rectBefore.x + rectBefore.width / 2
              const cy = rectBefore.y + rectBefore.height / 2

              // Phase 1: pointerdown before q commits.
              await page.mouse.move(cx, cy)
              await page.mouse.down()

              // Force/await the debounced search commit AND resulting render boundary while pointer is still down.
              await page.waitForURL((url) => url.searchParams.get('q') === 'report')
              await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))))

              // Target must still be connected and at the same vertical position while held.
              assert.equal(await betaRow.count(), 1, `${engine.name()} ${touch ? '390' : '1440'}: pressed folder row detached when q committed`)
              const rectDuring = await betaRow.boundingBox()
              assert.ok(rectDuring && Math.abs(rectDuring.y - rectBefore.y) < 2, `${engine.name()} ${touch ? '390' : '1440'}: pressed folder row shifted during hold`)

              // Phase 2: pointerup completes the click.
              await page.mouse.up()
              await page.waitForURL((url) => url.search === '?folder=beta', { timeout: 3000 })
              await page.getByText('beta-1.txt', { exact: true }).first().waitFor()
              assert.equal(await page.evaluate(() => history.length), entriesBefore + 1, `${engine.name()} ${touch ? '390' : '1440'}: folder must open exactly once`)

              // Cancel cleanup check: pointerdown -> q commits -> pointercancel -> results render cleanly, no navigation.
              await page.goto(`${base}/artifacts`)
              await betaRow.waitFor({ state: 'visible' })
              const { box: box2 } = await openFilterSearch(page)
              await box2.fill('report')
              await closeFilterSearch(page, true)
              const rect2 = await betaRow.boundingBox()
              assert.ok(rect2, `${engine.name()} ${touch ? '390' : '1440'}: beta row missing before cancel check`)
              await page.mouse.move(rect2.x + rect2.width / 2, rect2.y + rect2.height / 2)
              await page.mouse.down()
              await page.waitForURL((url) => url.searchParams.get('q') === 'report')
              await page.evaluate(() => window.dispatchEvent(new PointerEvent('pointercancel', { bubbles: true, pointerId: 1 })))
              await page.mouse.move(1, 1)
              await page.mouse.up().catch(() => {})
              await page.locator('.list-column a[data-id="report-root"]').waitFor({ state: 'visible' })
              assert.equal(new URL(page.url()).searchParams.get('q'), 'report', `${engine.name()} ${touch ? '390' : '1440'}: cancel should remain on search results`)
            } finally {
              await context.close()
            }
          }
        }],

        // 8. Regressions + dark mode smoke at 1440 and 390.
        ['8. regressions (file keeps search, folder clears search, Backspace stays put, Enter renames, Escape ring) + dark smoke', async () => {
          const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
          context.setDefaultTimeout(5000)
          const state = { tree: buildTree(), delayMs: 0 }
          await installArtifactsApi(context, state)
          try {
            const page = await context.newPage()
            await page.emulateMedia({ reducedMotion: 'reduce' })

            // File open keeps pending search.
            await page.goto(`${base}/artifacts?folder=alpha`)
            const alphaCol = page.getByRole('listbox', { name: 'alpha', exact: true })
            await alphaCol.getByRole('option', { name: /report-alpha\.txt/ }).waitFor()
            const { box } = await openFilterSearch(page)
            await box.fill('report')
            await closeFilterSearch(page, true)
            await alphaCol.getByRole('option', { name: /report-alpha\.txt/ }).click()
            await page.waitForURL((url) => url.searchParams.get('q') === 'report' && url.searchParams.get('id') === 'report-alpha')

            // Plain Backspace stays put, Enter renames, Escape keeps preview ring.
            await page.goto(`${base}/artifacts?folder=alpha-sub&id=deep-1`)
            const subCol = page.getByRole('listbox', { name: 'alpha-sub', exact: true })
            await subCol.getByRole('option', { name: /deep-1\.txt/, selected: true }).waitFor()
            await page.getByRole('region', { name: 'preview' }).getByRole('link', { name: 'full page' }).press('Escape')
            await page.waitForURL((url) => url.search === '?folder=alpha-sub')
            await subCol.locator('.finder-row.focused', { hasText: 'deep-1.txt' }).waitFor()
            await subCol.press('Backspace')
            await page.waitForTimeout(100)
            assert.equal(new URL(page.url()).search, '?folder=alpha-sub', `${engine.name()}: plain Backspace navigated away`)

            const alphaCol2 = page.getByRole('listbox', { name: 'alpha', exact: true })
            await alphaCol2.focus()
            await page.keyboard.press('Enter')
            const renameDlg = page.getByRole('dialog', { name: 'rename alpha-sub', exact: true })
            await renameDlg.waitFor({ state: 'visible' })
            await page.keyboard.press('Escape')
            await renameDlg.waitFor({ state: 'detached' })

            // Dark mode smoke at 1440 and 390.
            await page.emulateMedia({ colorScheme: 'dark' })
            await page.goto(`${base}/artifacts?folder=alpha&q=report&everywhere=1`)
            await page.locator('.list-column a[data-id="folder-deep-report-dir"]').waitFor()
            const deskOverflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth)
            assert.equal(deskOverflow, false, `${engine.name()} dark 1440: horizontal overflow`)
            if (shotsDir && engine.name() === 'chromium') {
              await page.screenshot({ path: join(shotsDir, 'desktop-folder-search-dark.png') })
            }

            await page.setViewportSize({ width: 390, height: 844 })
            await page.goto(`${base}/artifacts?folder=alpha&q=report&everywhere=1`)
            await page.locator('.list-column a[data-id="folder-deep-report-dir"]').waitFor()
            const phoneOverflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth)
            assert.equal(phoneOverflow, false, `${engine.name()} dark 390: horizontal overflow`)
            if (shotsDir && engine.name() === 'chromium') {
              await page.screenshot({ path: join(shotsDir, 'mobile-folder-search-dark.png') })
            }
          } finally {
            await context.close()
          }
        }],
      ]

      for (const [name, run] of cases) {
        if (caseFilter && !caseFilter.test(name)) continue
        let status = 'ok'
        try {
          await run()
        } catch (error) {
          status = `FAIL: ${error.message.split('\n')[0]}`
          failures.push(`${engine.name()} | ${name} | ${status}`)
        }
        results.push({ engine: engine.name(), case: name, status })
      }
    } finally {
      await browser.close()
    }
  }
} finally {
  console.table(results)
  await server?.close()
}

assert.equal(failures.join('\n'), '', 'artifact finder timing checks failed')
