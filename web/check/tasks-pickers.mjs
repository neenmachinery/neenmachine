// Run against Vite: node check/tasks-pickers.mjs http://127.0.0.1:<port>
import assert from 'node:assert/strict'
import { chromium, webkit } from 'playwright'

const base = process.argv[2]
const person = { name: 'fixture', login: null }
const stamp = '2026-01-01T00:00:00Z'
const audit = { created_by: person, updated_by: person, created_at: stamp, updated_at: stamp }
const ref = { id: 'a'.repeat(32), key: 'NM', name: 'neenmachine' }
const project = { ...ref, ...audit, description: '', archived: false, version: 1, ticket_count: 0, open_ticket_count: 0, doc_count: 0, arc_count: 1 }
const arc = { ...audit, id: 'b'.repeat(32), title: 'release', status: 'active', description: '', version: 1, progress: { done: 0, total: 0 }, project: ref }
const list = (items) => ({ items, total: items.length, offset: 0, limit: 50 })

for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    const page = await browser.newPage({ serviceWorkers: 'block' })
    await page.route('**/tasks/api/**', route => {
      const path = new URL(route.request().url()).pathname
      const json = {
        '/tasks/api/projects': list([project]),
        '/tasks/api/projects/NM/docs': list([]),
        '/tasks/api/projects/NM/arcs': list([arc]),
        '/tasks/api/views': { items: [], total: 0, limit: 100, offset: 0 },
        '/tasks/api/tickets': { items: [], has_more: false, next_cursor: null },
        '/tasks/api/changes': { items: [], next_cursor: 0, has_more: false, reset_required: false },
      }[path]
      return json ? route.fulfill({ json }) : route.abort()
    })
    await page.goto(`${base}/tasks?view=docs`)
    await page.getByRole('button', { name: /^filters/ }).click()
    const unselected = page.getByRole('combobox', { name: 'project choose a project', exact: true })
    await unselected.waitFor({ timeout: 5000 })
    await unselected.click()
    await page.getByRole('option', { name: /neenmachine/ }).click()
    await page.waitForURL(`${base}/tasks?view=docs&project=NM`)
    await page.getByRole('combobox', { name: 'project neenmachine', exact: true }).waitFor()

    await page.goto(`${base}/tasks`)
    await page.getByRole('button', { name: /^filters/ }).click()
    assert.equal(await page.getByRole('combobox', { name: /^arc / }).count(), 0)
    await page.getByRole('combobox', { name: 'project all active projects', exact: true }).click()
    await page.getByRole('option', { name: /neenmachine/ }).click()
    await page.waitForURL(`${base}/tasks?project=NM`)
    await page.getByRole('combobox', { name: 'arc all arcs' }).click()
    await page.getByRole('option', { name: /release/ }).click()
    await page.waitForURL(`${base}/tasks?project=NM&arc=${arc.id}`)
    await page.getByRole('combobox', { name: 'project neenmachine', exact: true }).click()
    await page.getByRole('option', { name: 'all active projects', exact: true }).click()
    await page.waitForURL(`${base}/tasks`)
    await page.getByRole('combobox', { name: 'project all active projects', exact: true }).waitFor()
    console.log(`${engine}: project accessible names, project selection, and arc clearing passed`)
  } finally {
    await browser.close()
  }
}
