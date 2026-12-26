// Run against Vite preview: node check/artifact-targets.mjs http://127.0.0.1:<port>
import assert from 'node:assert/strict'
import { chromium, webkit } from 'playwright'

const base = process.argv[2]
const created_at = '2026-12-02T06:00:00Z'
const parent = { id: 'archive', name: 'Research and documentation archive for distributed systems', parent_id: null, created_at }
const folder = { id: 'reviews', name: 'Architecture review materials and meeting records', parent_id: parent.id, created_at }
const sample = {
  id: 'notes', name: 'review-notes.txt', kind: 'text', mime: 'text/plain', size: 1820, sha256: '0'.repeat(64),
  folder_id: folder.id, created_at, raw_url: '/artifacts/api/files/notes/raw', download_url: '/artifacts/api/files/notes/raw?download=1',
}

for (const engine of [chromium, webkit]) {
  const browser = await engine.launch()
  try {
    // Include a coarse desktop to exercise the overview's coarse size without hiding it.
    for (const [width, height, hasTouch] of [[1440, 900, false], [1440, 900, true], [390, 844, true]]) {
      const page = await browser.newPage({ viewport: { width, height }, hasTouch, serviceWorkers: 'block' })
      try {
        page.setDefaultTimeout(5000)
        await page.route('**/api/**', route => {
          const { pathname, searchParams } = new URL(route.request().url())
          if (route.request().method() !== 'GET') return route.abort()
          if (pathname === '/artifacts/api/files') {
            const id = searchParams.get('folder')
            const items = id === folder.id ? [sample] : []
            return route.fulfill({ json: {
              items, total: items.length, path: id === folder.id ? [parent, folder] : id === parent.id ? [parent] : [],
              folders: id === parent.id ? [folder] : id ? [] : [parent], folder_total: id && id !== parent.id ? 0 : 1,
            } })
          }
          return route.fulfill({ json: { services: [], max_bytes: 1048576 } })
        })
        await page.goto(`${base}/artifacts?folder=${folder.id}`)
        const minimum = hasTouch ? 44 : 40
        const mode = `${engine.name()}/${width}/${hasTouch ? 'coarse' : 'fine'}`
        assert.ok(await page.evaluate(pointer => matchMedia(`(pointer: ${pointer})`).matches, hasTouch ? 'coarse' : 'fine'), `${mode}: expected primary pointer`)
        const overview = page.getByRole('complementary', { name: 'folder overview' })
        if (width === 1440) {
          const recent = overview.getByRole('link', { name: sample.name, exact: true })
          await recent.waitFor()
          const box = await recent.boundingBox()
          assert.ok(box.height >= minimum, `${mode}: recent upload link height ${box.height}px < ${minimum}px`)
          const row = await overview.getByRole('listitem').boundingBox()
          assert.equal(box.width, row.width, `${mode}: recent upload link must fill its row`)
          console.log(`ok ${mode}: full-row recent upload ${box.height}px`)
        } else {
          const file = page.getByRole('link', { name: new RegExp(sample.name.replace('.', '\\.')) })
          await file.waitFor()
          const box = await file.boundingBox()
          assert.ok(box.height >= minimum, `${mode}: file row height ${box.height}px < ${minimum}px`)
          console.log(`ok ${mode}: phone file row ${box.height}px`)
        }
        const overflow = page.getByRole('link', { name: `up to ${parent.name}`, exact: true })
        await overflow.waitFor()
        const box = await overflow.boundingBox()
        assert.ok(box.height >= minimum && box.width >= minimum, `${mode}: folded breadcrumb target ${box.width}×${box.height}px < ${minimum}×${minimum}px`)
        console.log(`ok ${mode}: folded breadcrumb ${box.width}×${box.height}px`)
      } finally { await page.close() }
    }
  } finally { await browser.close() }
}
