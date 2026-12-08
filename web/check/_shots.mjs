// Before/after screenshots of each migrated menu. usage: node shots.mjs <base-url> <label> <outdir>
import { chromium } from 'playwright'
const [base, tag, out] = process.argv.slice(2)
const now = new Date().toISOString()
const project = { id: '1'.repeat(32), key: 'UX', name: 'interaction sweep', description: '', archived: false, version: 1, ticket_count: 3, open_ticket_count: 3, doc_count: 0, arc_count: 1, created_at: now, updated_at: now, created_by: { name: 's', login: null }, updated_by: { name: 's', login: null } }
const ticket = (n) => ({ id: n.toString(16).padStart(32, '0'), key: `UX-${n}`, number: n, title: `ux ticket ${n}`, status: 'todo', priority: 'none', labels: [], comment_count: 0, version: 1, created_at: now, updated_at: now, project: { id: project.id, key: 'UX', name: project.name }, arc: null })
const full = { ...ticket(1), body: 'body', links: [], comments: [], created_by: project.created_by, updated_by: project.updated_by }
const arc = { id: 'a'.repeat(32), title: 'release arc', status: 'active', description: '', version: 1, progress: { done: 0, total: 1 }, created_at: now, updated_at: now, created_by: project.created_by, updated_by: project.updated_by, project: { id: project.id, key: 'UX', name: project.name } }
const artifact = { id: 'ux-artifact-id', name: 'ux-route-artifact.bin', mime: 'application/octet-stream', kind: 'other', size: 12, sha256: 'a'.repeat(64), created_at: now, folder_id: null, raw_url: '/artifacts/api/files/ux-artifact-id/raw', download_url: '/artifacts/api/files/ux-artifact-id/raw?download=1' }
const folder = { id: 'ux-folder', name: 'ux folder', parent_id: null, created_at: now }
const page0 = { items: [], total: 0, limit: 50, offset: 0 }
const json = {
  '/tasks/api/projects': { ...page0, items: [project], total: 1 }, '/tasks/api/tickets': { items: [1, 2, 3].map(ticket), next_cursor: null, has_more: false },
  '/tasks/api/changes': { items: [], next_cursor: 0, has_more: false, reset_required: false }, '/tasks/api/views': { ...page0, limit: 100 },
  '/tasks/api/projects/UX': project, '/tasks/api/projects/UX/arcs': { ...page0, items: [arc], total: 1 }, '/tasks/api/tickets/UX-1': full,
  '/activity/api/sources': { sources: [{ name: 'github', status: 'failed', last_polled_at: now, last_success_at: null, error: 'token expired' }, { name: 'linear', status: 'ok', last_polled_at: now, last_success_at: now, error: null }, { name: 'neenmachine', status: 'ok', last_polled_at: now, last_success_at: now, error: null }], kinds: { github: ['pr_opened', 'comment'], linear: ['issue_created'], neenmachine: ['service_up'] } },
  '/activity/api/events': { next: null, events: [{ id: 1, source: 'linear', kind: 'issue_created', title: 'ux activity', url: null, scope: null, actor: null, occurred_at: now }] },
  '/artifacts/api/files': { folders: [folder], path: [], items: [artifact], total: 1 }, '/artifacts/api/limits': { max_bytes: 2_000_000 },
  '/artifacts/api/files/ux-artifact-id': artifact, '/api/services': { checked_at: now, error: null, revision: 'x', storage: {}, services: [] },
}
const shots0 = [
  ['tasks-status-filter', '/tasks?project=UX', async (p, phone) => { if (phone) await p.getByRole('button', { name: /^filters/ }).click(); await p.getByRole('button', { name: 'any status', exact: true }).click() }],
  ['tasks-arc-filter', '/tasks?project=UX', async (p, phone) => { if (phone) await p.getByRole('button', { name: /^filters/ }).click(); await p.getByRole('combobox', { name: 'arc all arcs' }).or(p.getByRole('button', { name: 'arc all arcs' })).click() }],
  ['ticket-panel-status', '/tasks?id=UX-1', async (p) => { await p.getByRole('combobox', { name: 'status todo' }).or(p.getByRole('button', { name: 'status todo' })).first().click() }],
  ['activity-kind', '/activity', async (p) => { await p.getByRole('combobox', { name: 'kind key activity' }).or(p.getByRole('button', { name: 'kind key activity' })).click() }],
  ['activity-poll-failed', '/activity', async (p) => { await p.getByRole('button', { name: /github/ }).first().click() }],
  ['artifacts-new-folder', '/artifacts', async (p) => { await p.getByRole('button', { name: 'new folder', exact: true }).click() }],
  ['artifacts-curl', '/artifacts', async (p) => { await p.getByRole('button', { name: 'upload with curl', exact: true }).click() }],
  ['artifacts-folder-actions', '/artifacts?folder=ux-folder', async (p) => { await p.getByRole('button', { name: 'ux folder folder actions', exact: true }).click() }],
  ['artifact-file-actions', '/artifacts/ux-artifact-id', async (p) => { await p.getByRole('button', { name: 'file actions', exact: true }).click() }],
]
const shots = shots0.filter(([n]) => !process.env.ONLY || process.env.ONLY.split(',').includes(n))
const b = await chromium.launch()
for (const [vw, vh, phone] of [[1440, 900, false], [390, 844, true]]) for (const scheme of ['light', 'dark']) {
  const c = await b.newContext({ viewport: { width: vw, height: vh }, colorScheme: scheme, hasTouch: phone, isMobile: phone, serviceWorkers: 'block' })
  for (const [name, path, open] of shots) {
    const p = await c.newPage()
    await p.route('**/*', r => { const u = new URL(r.request().url()); if (u.origin !== new URL(base).origin) return r.continue()
      if (u.pathname === '/artifacts/api/files' && u.searchParams.get('folder') === 'ux-folder') return r.fulfill({ json: { folders: [], path: [folder], items: [], total: 0 } })
      return u.pathname in json ? r.fulfill({ json: json[u.pathname] }) : u.pathname.includes('/api/') ? r.fulfill({ json: {} }) : r.continue() })
    try {
      const errs = []; p.on('pageerror', e => errs.push(e.message)); p.on('request', r => process.env.DBG && r.url().includes('/api/') && console.log(r.url()))
      await p.goto(base + path); await p.waitForTimeout(800)
      if (process.env.DBG) { await p.screenshot({ path: `${out}/dbg-${name}.png` }); console.log(name, errs) }
      await open(p, phone); await p.waitForTimeout(500)
      await p.screenshot({ path: `${out}/${name}-${vw}-${scheme}-${tag}.png` })
    } catch (e) { console.log('skip', name, vw, scheme, tag, e.message.split('\n')[0]) }
    await p.close()
  }
  await c.close()
}
await b.close()
