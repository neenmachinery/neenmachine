// Local browser regression check against Vite preview (see header-width.mjs for Playwright setup).
// Run: node check/tasks-pickers.mjs http://127.0.0.1:<port>
import assert from 'node:assert/strict'

const { chromium, webkit } = (await import(process.env.PLAYWRIGHT ?? 'playwright')).default
const base = process.argv[2]
const time = '2026-12-01T00:00:00Z'
const audit = { created_at: time, updated_at: time, created_by: { name: 'zeta', login: null }, updated_by: { name: 'zeta', login: null } }
const project = (n, key, name) => ({ id: n.repeat(32), key, name, description: '', archived: false, version: 1, ticket_count: 0, open_ticket_count: 0, doc_count: 0, arc_count: 1, ...audit })
const projects = [project('a', 'AA', 'alpha project'), project('b', 'ZEBRA', 'zebra crossing')]
const ref = ({ id, key, name }) => ({ id, key, name })
const arc = (n, title) => ({ id: n.repeat(32), title, status: 'active', description: '', version: 1, progress: { done: 0, total: 0 }, project: ref(projects[0]), ...audit })
const arcs = [arc('c', 'beta arc'), arc('d', 'zebra arc')]
const page = (items) => ({ items, total: items.length, limit: 50, offset: 0 })
const found = (items, q, text) => items.filter((item) => text(item).toLowerCase().includes((q ?? '').toLowerCase()))

// Each picker, where it shows its chosen label first.
const pickers = [
  ['project filter, project chosen', '/tasks?view=tickets&project=AA', '.filter-bar', 'project', 'alpha project'],
  ['project filter, none chosen', '/tasks?view=tickets', '.filter-bar', 'project', 'all active projects'],
  ['docs project', '/tasks?view=docs&project=AA', '.filter-bar', 'project', 'alpha project'],
  ['arc filter', `/tasks?view=tickets&project=AA&arc=${arcs[0].id}`, '.filter-bar', 'arc', 'beta arc'],
  ['new-ticket project', '/tasks?view=tickets&id=new', 'form', 'project', 'alpha project'],
]
const dismiss = {
  Tab: (tab) => tab.keyboard.press('Tab'),
  Escape: (tab) => tab.keyboard.press('Escape'),
  'click outside': (tab, scope) => tab.locator(scope === 'form' ? 'form.tasks-form h2' : '.tasks .page-header h1').click(),
}
const failures = []
for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    const tab = await browser.newPage({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
    await tab.route('**/api/**', (route) => {
      const url = new URL(route.request().url())
      const q = url.searchParams.get('q')
      const path = url.pathname.replace('/tasks/api', '')
      if (route.request().method() !== 'GET') return route.abort()
      if (path === '/projects') return route.fulfill({ json: page(found(projects, q, ({ key, name }) => `${key} ${name}`)) })
      const one = projects.find(({ key }) => path === `/projects/${key}`)
      if (one) return route.fulfill({ json: one })
      if (path === '/projects/AA/arcs') return route.fulfill({ json: page(found(arcs, q, ({ title }) => title)) })
      const chosenArc = arcs.find(({ id }) => path === `/arcs/${id}`)
      if (chosenArc) return route.fulfill({ json: chosenArc })
      if (path === '/tickets') return route.fulfill({ json: { items: [], next_cursor: null, has_more: false } })
      if (path === '/changes') return route.fulfill({ json: { items: [], next_cursor: 0, has_more: false, reset_required: false } })
      return route.fulfill({ json: { ...page([]), services: [] } })
    })
    for (const [name, url, scope, label, chosen] of pickers) {
      for (const [action, close] of Object.entries(dismiss)) {
        await tab.goto(base + url)
        const field = tab.locator(scope).getByRole('combobox', { name: label, exact: true })
        await tab.waitForFunction(([node, text]) => node.value === text, [await field.elementHandle(), chosen])
        await field.click()
        await tab.keyboard.press('ControlOrMeta+a')
        await tab.keyboard.press('Backspace')
        await tab.locator('.choice-popup').waitFor({ state: 'visible' })
        assert.equal(await field.inputValue(), '', `${engine} ${name}: field stays empty while popup is open`)
        await tab.keyboard.type('zeb', { delay: 30 })
        assert.equal(await field.inputValue(), 'zeb', `${engine} ${name}: clear-then-type does not append to the old label`)
        await tab.getByRole('option', { name: label === 'arc' ? /zebra arc/ : /zebra crossing/ }).waitFor()
        const currentUrl = tab.url()
        await close(tab, scope)
        await tab.locator('.choice-popup').waitFor({ state: 'detached' })
        const actual = await field.inputValue()
        if (actual !== chosen) failures.push(`${engine} ${name}, ${action}: expected "${chosen}", got "${actual}"`)
        assert.equal(tab.url(), currentUrl, `${engine} ${name}, ${action}: dismiss does not change the selection`)
      }
    }
    await tab.close()
  } finally {
    await browser.close()
  }
}
assert.equal(failures.join('\n'), '', 'a picker restores the selected label after dismissing without a pick')
console.log('tasks pickers: clear-then-type and three dismissal paths passed in Chromium and WebKit')
