// Run against a local Vite server: node check/tasks-project-overview.mjs http://127.0.0.1:<port>
import assert from 'node:assert/strict'
import { chromium } from 'playwright'

const base = process.argv[2]
assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/)

const stamp = '2026-12-01T00:00:00Z'
const author = { name: 'fixture', login: null }
const audit = { created_at: stamp, updated_at: stamp, created_by: author, updated_by: author }
const emptyProject = {
  id: '00000000000000000000000000000001',
  key: 'EMPTY',
  name: 'empty project',
  description: '',
  archived: false,
  version: 1,
  ticket_count: 3,
  open_ticket_count: 1,
  arc_count: 3,
  doc_count: 0,
  ...audit,
}
const activeProject = {
  id: '00000000000000000000000000000002',
  key: 'BUSY',
  name: 'busy project',
  description: '',
  archived: false,
  version: 1,
  ticket_count: 1,
  open_ticket_count: 1,
  arc_count: 0,
  doc_count: 0,
  ...audit,
}
const arcs = [
  { id: '00000000000000000000000000000011', title: 'Zero Total Arc', description: '', status: 'planned', version: 1, project: { id: emptyProject.id, key: emptyProject.key, name: emptyProject.name }, progress: { done: 0, total: 0 }, ...audit },
  { id: '00000000000000000000000000000012', title: 'Empty Progress Arc', description: '', status: 'active', version: 1, project: { id: emptyProject.id, key: emptyProject.key, name: emptyProject.name }, progress: { done: 0, total: 3 }, ...audit },
  { id: '00000000000000000000000000000013', title: 'Partial Progress Arc', description: '', status: 'active', version: 1, project: { id: emptyProject.id, key: emptyProject.key, name: emptyProject.name }, progress: { done: 2, total: 3 }, ...audit },
]
const unassignedTicket = {
  id: '00000000000000000000000000000021',
  number: 1,
  key: 'BUSY-1',
  title: 'Loose ticket',
  status: 'todo',
  priority: 'none',
  labels: [],
  body: '',
  links: [],
  version: 1,
  comment_count: 0,
  arc: null,
  project: { id: activeProject.id, key: activeProject.key, name: activeProject.name },
  ...audit,
}

const browser = await chromium.launch()
try {
  for (const colorScheme of ['dark', 'light']) {
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme, serviceWorkers: 'block' })
    await page.route('**/api/services', (route) => route.fulfill({ json: { services: [] } }))
    await page.route('**/tasks/api/**', (route) => {
      const url = new URL(route.request().url())
      const path = url.pathname.slice('/tasks/api'.length)
      if (path === '/changes') return route.fulfill({ json: { items: [], next_cursor: 0, has_more: false, reset_required: false } })
      if (path === '/projects') return route.fulfill({ json: { items: [emptyProject, activeProject], total: 2, limit: 50, offset: 0 } })
      if (path === '/projects/EMPTY') return route.fulfill({ json: emptyProject })
      if (path === '/projects/BUSY') return route.fulfill({ json: activeProject })
      if (path === '/projects/EMPTY/arcs') return route.fulfill({ json: { items: arcs, total: arcs.length, limit: 50, offset: 0 } })
      if (path === '/projects/BUSY/arcs') return route.fulfill({ json: { items: [], total: 0, limit: 50, offset: 0 } })
      if (path === '/tickets') {
        const project = url.searchParams.get('project')
        const items = project === 'BUSY' ? [unassignedTicket] : []
        return route.fulfill({ json: { items, next_cursor: null, has_more: false } })
      }
      return route.fulfill({ status: 404, json: { code: 'not_found', detail: 'not found' } })
    })

    // 1. Project with no unassigned tickets hides "view all" and renders progress tracks for all arcs.
    await page.goto(`${base}/tasks?view=projects&id=EMPTY`)
    const panel = page.locator('main .detail-panel')
    await panel.getByText('no unassigned tickets.', { exact: true }).waitFor()
    assert.equal(
      await panel.getByRole('link', { name: 'view all', exact: true }).count(),
      0,
      `${colorScheme}: unassigned "view all" link must be hidden when there are no unassigned tickets`,
    )

    const panelBg = await panel.evaluate((el) => getComputedStyle(el).backgroundColor)

    // Zero-total arc (0 / 0): visible empty track, no invalid role="meter".
    const zeroRow = panel.locator('a', { hasText: 'Zero Total Arc' })
    await zeroRow.waitFor()
    assert.equal(await zeroRow.locator('[role="meter"]').count(), 0, `${colorScheme}: 0/0 arc must not emit role="meter"`)
    const zeroTrack = zeroRow.locator('span', { hasText: /^0 \/ 0$/ }).locator('+ span')
    assert.equal(await zeroTrack.count(), 1, `${colorScheme}: 0/0 arc must render a progress track`)
    const zeroInfo = await zeroTrack.evaluate((el) => {
      const rect = el.getBoundingClientRect()
      const style = getComputedStyle(el)
      const inner = el.firstElementChild ? getComputedStyle(el.firstElementChild) : null
      return {
        width: rect.width,
        height: rect.height,
        borderTopWidth: style.borderTopWidth,
        borderTopStyle: style.borderTopStyle,
        borderTopColor: style.borderTopColor,
        innerBg: inner?.backgroundColor ?? null,
      }
    })
    assert.ok(zeroInfo.width >= 40 && zeroInfo.height >= 8, `${colorScheme}: 0/0 track must be visible, got ${zeroInfo.width}x${zeroInfo.height}`)

    // Empty progress arc (0 / 3): preserves role="meter" semantics and visible track.
    const emptyRow = panel.locator('a', { hasText: 'Empty Progress Arc' })
    const emptyMeter = emptyRow.getByRole('meter', { name: 'tickets complete' })
    assert.equal(await emptyMeter.getAttribute('aria-valuenow'), '0')
    assert.equal(await emptyMeter.getAttribute('aria-valuemax'), '3')
    const emptyTrack = emptyRow.locator('span', { hasText: /^0 \/ 3$/ }).locator('+ span')
    assert.equal(await emptyTrack.count(), 1, `${colorScheme}: 0/3 arc must render a progress track wrapper`)
    const emptyInfo = await emptyTrack.evaluate((el) => {
      const style = getComputedStyle(el)
      const meter = el.querySelector('[role="meter"]')
      return {
        borderTopWidth: style.borderTopWidth,
        borderTopStyle: style.borderTopStyle,
        borderTopColor: style.borderTopColor,
        meterBg: meter ? getComputedStyle(meter).backgroundColor : null,
      }
    })

    // Partial progress arc (2 / 3): preserves Meter semantics and non-zero fill.
    const partialRow = panel.locator('a', { hasText: 'Partial Progress Arc' })
    const partialMeter = partialRow.getByRole('meter', { name: 'tickets complete' })
    assert.equal(await partialMeter.getAttribute('aria-valuenow'), '2')
    assert.equal(await partialMeter.getAttribute('aria-valuemax'), '3')
    const fillWidth = await partialMeter.locator('> span').evaluate((el) => el.getBoundingClientRect().width)
    assert.ok(fillWidth > 20, `${colorScheme}: 2/3 arc fill should be visible, got ${fillWidth}px`)

    if (colorScheme === 'dark') {
      for (const [label, info] of [['0/0', zeroInfo], ['0/3', emptyInfo]]) {
        assert.equal(info.borderTopStyle, 'solid', `dark ${label}: track should have a solid border`)
        assert.notEqual(info.borderTopWidth, '0px', `dark ${label}: track border width must be non-zero`)
        assert.notEqual(info.borderTopColor, panelBg, `dark ${label}: track border color must differ from panel background`)
      }
      assert.notEqual(zeroInfo.innerBg, panelBg, 'dark 0/0: track fill background must differ from panel background')
      assert.notEqual(emptyInfo.meterBg, panelBg, 'dark 0/3: meter track background must differ from panel background')
    } else {
      assert.equal(zeroInfo.borderTopWidth, '0px', 'light 0/0: preserve light theme without dark border')
      assert.equal(emptyInfo.borderTopWidth, '0px', 'light 0/3: preserve light theme without dark border')
    }

    // 2. Project with unassigned tickets keeps "view all" link.
    await page.goto(`${base}/tasks?view=projects&id=BUSY`)
    await panel.getByText('Loose ticket', { exact: true }).waitFor()
    const viewAll = panel.getByRole('link', { name: 'view all', exact: true })
    assert.equal(await viewAll.count(), 1, `${colorScheme}: unassigned "view all" link must appear when unassigned tickets exist`)
    assert.equal(await viewAll.getAttribute('href'), '/tasks?view=tickets&project=BUSY&arc=none')

    await page.close()
  }
  console.log('tasks-project-overview: passed')
} finally {
  await browser.close()
}
