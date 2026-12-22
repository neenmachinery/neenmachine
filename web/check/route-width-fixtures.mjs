import assert from 'node:assert/strict'
import { mkdir, readFile } from 'node:fs/promises'
import { join } from 'node:path'
import { matchRoutes } from 'react-router'
import { healthFixture } from './machine-health-fixture.mjs'

const now = new Date().toISOString()
const digest = 'a47c39f18b0d71e2'.repeat(12)
const file = `services/archive/snapshots/${digest}/index.ts`
const url = `https://assets.example.test/archive/snapshots/${digest}`
const line = `export const manifestLocation = '${url}';`
const columns = ['Dataset', 'Build', 'Snapshot', 'Input', 'Checksum', 'Storage', 'Owner', 'Outcome']
const cells = columns.map((_, i) => `${i + 1}-${digest.slice(i, i + 64)}`)
const markdown = [
  'The new snapshot format keeps publication metadata separate from object storage. Readers can verify integrity without downloading the entire archive.',
  `[Archive manifest](${url})`,
  `| ${columns.join(' | ')} |\n| ${columns.map(() => '---').join(' | ')} |\n| ${cells.join(' | ')} |`,
  `\`\`\`ts\n${line}\n\`\`\``,
  '```mermaid\nflowchart LR\n  Input[Snapshot metadata] --> Validate[Validate object digest]\n  Validate --> Publish[Publish versioned snapshot]\n```',
].join('\n\n')
const title = 'Retain existing snapshot readers while migrating publication metadata to the new archive service'
const activityTime = '2026-11-26T14:30:00Z'
const prUrl = 'https://github.com/example/archive/pull/247'
const event = { id: 247, source: 'github', kind: 'pr_opened', title, url: prUrl, scope: 'example/archive', actor: 'release-maintainer', occurred_at: activityTime }
const pr = {
  type: 'github_pr', context: { type: 'pr', number: 247, title, url: prUrl }, state: 'open', author: event.actor,
  body: markdown,
  checks: { total: 5, passed: 3, failed: 1, pending: 1, other: 0, truncated: false },
  reviews: { total: 2, approved: 1, changes_requested: 0, commented: 1, dismissed: 0, truncated: false },
  conversation: { items: Array.from({ length: 12 }, (_, i) => ({ id: `review-${i}`, author: 'release-maintainer', created_at: activityTime,
    state: i === 11 ? 'approved' : null, event: i === 11, body: `Snapshot validation note ${i + 1}: continue to serve existing archive manifest readers.` })) },
  problems: {},
  head: `refs/heads/archive/snapshot-${digest}`, base: 'main', created_at: activityTime, merged_at: null, closed_at: null, labels: ['data migration'],
  files: [file, 'services/archive/reader.ts', 'services/archive/writer.ts', 'services/archive/index.ts'].map(filename => ({
    filename, status: 'modified', additions: 1, deletions: 1, patch: `@@ -10,1 +10,1 @@\n-export const manifestLocation = null;\n+${line}\n // Keep existing readers working.`, patch_truncated: false,
  })), files_truncated: false,
}
const activity = {
  '/activity/api/sources': { sources: ['github', 'linear', 'neenmachine'].map(name => ({ name, status: 'never', last_polled_at: null, last_success_at: null, error: null })), kinds: { github: ['pr_opened'], linear: [], neenmachine: [] } },
  '/activity/api/events': { events: [event], next: null },
  '/activity/api/events/247/detail': { event, detail: pr, error: null },
}

const service = { name: 'archive-maintenance', route: '/archive', health: { state: 'up', latency_ms: 2, detail: url }, schedule: [] }
const home = { '/api/services': { checked_at: now, error: null, revision: digest.slice(0, 40), storage: { data: null, artifacts: null, shared: false }, services: [service] } }
const row = { id: 'archive', title: `${title}: snapshot-${digest}`, updated_at: now, archived_at: null, running: false, preview: `Compare the archived manifest at ${url} with today’s release.` }
const agent = {
  '/agent/api/accounts': { revision: 1, accounts: [], providers: [], resident_conversation_id: null },
  '/agent/api/status': { engine: 'ready' },
  '/agent/api/history': { conversations: [row] },
  '/agent/api/main': { conversation_id: 'main', queue: [], active: null, warnings: [], status: { state: 'ready' }, has_older: false, messages: [{ id: 'answer', role: 'assistant', text: markdown, state: null, tool: null, delivery_id: null }], last_event_id: 0 },
  '/agent/api/main/events': { contentType: 'text/event-stream', body: ': fixture\n\n' },
}
const collection = items => ({ items, total: items.length, limit: 50, offset: 0 })
const uid = i => i.toString(16).repeat(32)
const author = { name: 'release-maintainer', login: null }
const stamp = { created_at: now, updated_at: now, created_by: author, updated_by: author, version: 1 }
const project = { ...stamp, id: uid(1), key: 'ARC', name: 'Archive migration', description: markdown, archived: false, ticket_count: 1, open_ticket_count: 1, doc_count: 1, arc_count: 1 }
const arc = { ...stamp, id: uid(2), project, title: `${title} and validating restored manifests against the regional replicas before retiring the old storage queue`, description: markdown, status: 'planned', progress: { done: 0, total: 1 } }
const doc = { ...stamp, id: uid(3), project, title, body: markdown }
const ticket = { ...stamp, id: uid(4), number: 247, key: 'ARC-247', project, arc: null, title, body: markdown, status: 'todo', priority: 'none', labels: [], links: [], comment_count: 0 }
const tasks = {
  '/tasks/api/projects': collection([project]), '/tasks/api/projects/ARC': project,
  '/tasks/api/projects/ARC/arcs': collection([arc]), '/tasks/api/projects/ARC/docs': collection([doc]),
  [`/tasks/api/arcs/${arc.id}`]: arc, [`/tasks/api/docs/${doc.id}`]: doc,
  '/tasks/api/tickets': { items: [ticket], has_more: false, next_cursor: null },
  '/tasks/api/tickets/ARC-247': ticket, '/tasks/api/tickets/ARC-247/comments': collection([]),
  '/tasks/api/changes': { items: [], has_more: false, next_cursor: 0, reset_required: false }, '/tasks/api/views': collection([]),
}
const board = { id: uid(5), title: `${title} — snapshot-${digest.slice(0, 80)}`, revision: 1, updated_at: now }
const boards = { '/board/api/boards': collection([board]), '/board/api/trash': collection([{ ...board, deleted_at: now, purge_at: '2099-01-01T00:00:00Z' }]) }
const folders = ['Archive', 'Manifests', 'Migration', 'Scheduled builds', `snapshot-${digest}`].map((name, i) => ({ id: `folder-${i}`, name, parent_id: i ? `folder-${i - 1}` : null, created_at: now }))
const formats = [
  ['text', 'ts', 'text/plain', line],
  ['csv', 'csv', 'text/csv', `${columns.join(',')}\n${cells.join(',')}`],
  ['markdown', 'md', 'text/markdown', markdown],
  ['image', 'svg', 'image/svg+xml', '<svg xmlns="http://www.w3.org/2000/svg" width="1600" height="900"><rect width="1600" height="900" fill="#555"/></svg>'],
]
const artifacts = formats.map(([kind, extension, mime, body], index) => {
  const id = uid(6 + index)
  const raw_url = `/artifacts/api/files/${id}/raw`
  return { id, kind, mime, name: `snapshot-${digest.slice(0, kind === 'image' ? 180 : 96)}.${extension}`, size: body.length, sha256: digest.slice(0, 64), created_at: now, folder_id: folders.at(-1).id, folder_path: folders, raw_url, download_url: `${raw_url}?download=1` }
})
const artifactResponses = {
  '/artifacts/api/limits': { max_bytes: 2_000_000 },
  '/artifacts/api/files': request => {
    const depth = folders.findIndex(folder => folder.id === request.searchParams.get('folder')) + 1
    const items = depth === folders.length || request.searchParams.has('everywhere') ? artifacts : []
    return { json: { folders: folders.slice(depth, depth + 1), path: folders.slice(0, depth), items, total: items.length } }
  },
  ...Object.fromEntries(artifacts.flatMap((artifact, i) => [[`/artifacts/api/files/${artifact.id}`, artifact], [artifact.raw_url, { contentType: artifact.mime, body: formats[i][3] }]])),
}
const kitCss = await readFile(new URL('../kit/v2/nm-page.css', import.meta.url), 'utf8')
const kitFontRegular = await readFile(new URL('../kit/v2/fonts/IoskeleyMono-Regular.woff2', import.meta.url))
const kitFontMedium = await readFile(new URL('../kit/v2/fonts/IoskeleyMono-Medium.woff2', import.meta.url))
const readerPath = `/width-fixture/${digest}.html`
const readerHtml = `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Archive migration fixture</title>
  <link rel="stylesheet" href="/_kit/v2/nm-page.css">
</head>
<body>
  <main class="page">
    <header><h1>archive migration fixture</h1><p class="meta">kit v2 overflow fixture</p></header>
    <table class="text" id="kit-table-wide" tabindex="0">
      <caption>Table 1. Archive deployment</caption>
      <thead><tr><th>Service</th><th>Route</th><th>Port</th><th>Status</th><th>Endpoint URL</th><th>Recommendation</th></tr></thead>
      <tbody>
        <tr><td>artifacts</td><td><code>/artifacts</code></td><td>8102</td><td>healthy</td><td>${url}/pages/scroll-cue-check</td><td>Keep unbroken report columns scrollable on mobile.</td></tr>
        <tr><td>documents</td><td><code>/documents</code></td><td>8101</td><td>ready</td><td>${url}/vault/status-check</td><td>Verify snapshot integrity after restore drill.</td></tr>
      </tbody>
    </table>
    <table class="text" id="kit-table-narrow">
      <caption>Table 2. Fits</caption>
      <thead><tr><th>Name</th><th>Port</th></tr></thead>
      <tbody><tr><td>dashboard</td><td>8100</td></tr></tbody>
    </table>
    <div class="scroll" id="kit-scroll-wide" tabindex="0">
      <table style="min-width:600px">
        <thead><tr><th>Metric</th><th>Baseline</th><th>Current</th><th>Delta</th><th>Notes</th></tr></thead>
        <tbody><tr><td>Latency</td><td>14 ms</td><td>11 ms</td><td>-3 ms</td><td>Measured on loopback</td></tr></tbody>
      </table>
    </div>
    <div class="scroll" id="kit-scroll-narrow">
      <table>
        <thead><tr><th>Name</th><th>State</th></tr></thead>
        <tbody><tr><td>caddy</td><td>up</td></tr></tbody>
      </table>
    </div>
    <pre id="kit-pre-wrap"><code>${line}</code></pre>
    <pre id="kit-pre-nowrap" style="white-space:pre" tabindex="0"><code>${line}</code></pre>
    <div class="codeblock">
      <div class="codebar"><span>snippet.ts</span><span>ts</span></div>
      <pre id="kit-codeblock-pre" style="white-space:pre" tabindex="0"><code>${line}</code></pre>
    </div>
    <div class="scroll" id="kit-scroll-pre" tabindex="0">
      <pre id="kit-pre-in-scroll" style="white-space:pre;width:max-content"><code>${line}</code></pre>
    </div>
  </main>
</body>
</html>`
const section = `migration-section-${digest.slice(0, 46)}`
const media = `migration-recording-${digest.slice(0, 44)}`
const anchorLabels = [`section ${section}`, `${media} @ 1:12`]
const publication = { id: uid(10), title, updated_at: now, size: 1024, file_count: 1, version: 1,
  subtitle: 'Release documentation for the storage migration', kind: null, tags: [`archive-${digest.slice(0, 60)}`], duration_sec: null, reading_time_min: null, author: null, source_ticket: null, cover_url: null, last_opened_at: now, done_at: null, progress: { section, media: { [media]: 72 } }, series: null }
const secondPart = { ...publication, id: uid(13), title: 'Roll back the archive migration', last_opened_at: null, series: { slug: 'archive-migration', title: `${title} ${digest.slice(0, 72)}`, position: 2 } }
const seriesPart = { ...publication, series: { ...secondPart.series, position: 1 }, title: `${title} ${digest.slice(0, 72)}` }
const readerNote = { id: 1, page_id: publication.id, version: 1, section: digest.slice(0, 64), media: null, at: null, body: [`${title} ${url}`, ...Array.from({ length: 13 }, (_, i) => `note line ${i + 1}`)].join('\n'), author: `reviewer-${digest.slice(0, 96)}`, created_at: now, status: 'open', resolved_at: null, resolved_by: null, resolved_version: null }
const pages = {
  '/artifacts/api/pages': request => ({ json: (request.searchParams.has('q') ? [{ ...seriesPart, match: { at: null, snippet: [{ text: `Snapshot ${url}`, hit: true }] } }] : [seriesPart, secondPart]).map(part => ({ ...part, url: new URL(readerPath, request).href })) }),
  [`/artifacts/api/pages/${publication.id}`]: request => ({ json: { ...seriesPart, url: new URL(readerPath, request).href } }),
  '/artifacts/api/page-notes': { notes: [readerNote], next_after: 1, has_more: false, reset_required: false },
  [readerPath]: { contentType: 'text/html; charset=utf-8', body: readerHtml },
  '/_kit/v2/nm-page.css': { contentType: 'text/css; charset=utf-8', headers: { 'access-control-allow-origin': 'null' }, body: kitCss },
  '/_kit/v2/fonts/IoskeleyMono-Regular.woff2': { contentType: 'font/woff2', headers: { 'access-control-allow-origin': 'null' }, body: kitFontRegular },
  '/_kit/v2/fonts/IoskeleyMono-Medium.woff2': { contentType: 'font/woff2', headers: { 'access-control-allow-origin': 'null' }, body: kitFontMedium },
}
const relay = Object.fromEntries(['messages', 'joins', 'machines', 'enrollment-tokens'].map(name => [`/relay/api/admin/${name}`, { items: [], next_cursor: null }]))
const health = { '/api/machines': { machines: healthFixture().map(machine => ({ ...machine, name: `${machine.name} archive-${digest}` })) } }
const absent = { status: 404, json: { detail: 'fixture not found' } }
const failed = { status: 503, json: { detail: 'fixture unavailable' } }
const boardPath = `/board/${board.id}`
const boardApi = `/board/api/boards/${board.id}`
const presence = { presence_id: uid(11), actor: { ...author, kind: 'human' }, connected: true, status: 'editing', focus: [], target: null }
const editor = {
  [`${boardApi}/scene`]: { ...board, cursor: 0, elements: [], tombstones: [], presence: [] },
  [`${boardApi}/history`]: { items: [{ operation_id: uid(14), cursor: 1, board_revision: 1, actor: presence.actor, summary: file, occurred_at: now, touched_ids: [], can_undo: false }], next_before: null },
}
const taskTrash = { id: uid(12), root_type: 'ticket', root_id: ticket.id, key: ticket.key, title: `${title} ${digest}`, project, deleted_at: now, counts: { arcs: 0, tickets: 1, docs: 0 } }
const trashProject = { ...project, name: 'Regional archive migration and snapshot reader compatibility' }
const projectBatch = { ...taskTrash, id: uid(14), root_type: 'project', root_id: trashProject.id,
  key: trashProject.key, project: trashProject, title: arc.title, counts: { arcs: 2, tickets: 13, docs: 4 },
  deleted_by: { name: 'Regional snapshot migration and disaster recovery maintainers', login: null } }
const batchSelector = `[data-batch="${projectBatch.id}"]`
const blockedRestore = `/tasks/api/trash/${taskTrash.id}/restore`
const blockedMessage = 'project ARC is in trash; restore it first.'
tasks['/tasks/api/trash'] = collection([taskTrash, projectBatch])

async function openTrashBatch(page) {
  await page.locator(`[data-batch="${taskTrash.id}"]`).getByRole('button', { name: /^restore / }).press('Enter')
  const open = page.getByRole('button', { name: 'open project batch', exact: true })
  await open.waitFor()
  await open.press('Enter')
  const batch = page.locator(batchSelector)
  const heading = batch.locator('h4:focus-visible')
  await heading.waitFor()
  assert.equal(await heading.innerText(), `${projectBatch.key} · ${projectBatch.title}`)
  const date = await batch.locator(`time[datetime="${projectBatch.deleted_at}"]`).innerText()
  assert.ok(date.trim(), 'the selected batch renders its deletion date')
  assert.equal(await batch.innerText().then(text => text.replace(/\s+/g, ' ').trim()), [
    `${projectBatch.key} · ${projectBatch.title}`, `project ${trashProject.name} (${trashProject.key})`,
    '2 arcs · 13 tickets · 4 docs', `deleted ${date} · by ${projectBatch.deleted_by.name}`, 'restore',
  ].join(' '))
  await heading.press(page.context().browser().browserType().name() === 'webkit' ? 'Alt+Tab' : 'Tab')
  await batch.getByRole('button', { name: `restore ${projectBatch.key} · ${projectBatch.title}`, exact: true }).and(page.locator(':focus-visible')).waitFor()
  await open.and(page.locator(':visible')).waitFor()
}
const artifactTrash = { id: uid(12), root_id: artifacts[0].id, root_type: 'file', name: artifacts[0].name, kind: 'text', deleted_at: now, path: folders, folders: 0, files: 1, size: line.length }
artifactResponses['/artifacts/api/trash'] = collection([artifactTrash])
const address = `archive/project-${digest.slice(0, 32)}/worker-${digest.slice(0, 64)}`
const future = '2099-01-01T00:00:00Z'
const relayRecords = {
  messages: [{ id: uid(1), from: address, to: 'archive/production/reviewer', from_session_id: uid(2), to_session_id: uid(3), kind: 'message', title, body: `${title} ${url}`, in_reply_to: null, created_at: now, expires_at: future, delivery_state: 'pending import', acknowledged_at: null }],
  joins: [{ id: uid(4), machine_id: uid(5), address, session_id: digest, lease_expires_at: future, state: 'active' }],
  machines: [{ id: uid(5), slug: `archive-${digest}`, created_at: now, revoked_at: null }],
  'enrollment-tokens': [{ id: uid(6), created_at: now, expires_at: future }],
}
const populatedRelay = Object.fromEntries(Object.entries(relayRecords).map(([name, items]) => [`/relay/api/admin/${name}`, { items, next_cursor: null }]))
// Activate fixture navigation with the keyboard in both engines. Pointer behavior is covered by the interaction sweep.
const click = (role, name) => page => page.getByRole(role, { name, exact: true }).first().press('Enter')
const selectRelay = page => page.locator('.list-column .row a').first().press('Enter')
const detailEvent = (kind, detail, extra = {}) => {
  const item = { ...event, kind, ...extra }
  return { ...activity, '/activity/api/events': { events: [item], next: null }, '/activity/api/events/247/detail': { event: item, detail, error: null } }
}
const activityPreview = `${Array.from({ length: 96 }, (_, i) => `// Snapshot reader validation ${i + 1}`).join('\n')}\n${line}`
const activityTicketUrl = '/tasks?view=tickets&project=ARC&id=ARC-247'
const ticketComment = { id: uid(13), author, body: markdown, created_at: activityTime, event: true }
const operational = { type: 'neenmachine', revision: digest, run_error: `cannot read ${file}`, service: service.name, disk_free_pct: null, artifact_id: null }


const issueUrl = 'https://github.com/example/archive/issues/247'
const activityArtifact = { ...artifacts[0], size: activityPreview.length, created_at: activityTime }
const activityFilesFallback = { ...pr, files: [
  { ...pr.files[0], patch_truncated: true },
  { filename: 'docs/snapshot.png', status: 'added', additions: 0, deletions: 0, patch: null, patch_truncated: false },
  { filename: 'services/archive/generated.ts', status: 'modified', additions: 320, deletions: 0, patch: null, patch_truncated: false },
] }
const activityReply = (status, error) => ({ ...activity, '/activity/api/events/247/detail': { status, json: { event, detail: null, error } } })

const fixtures = [
  { label: 'activity-pr-description', path: '/activity?id=247', responses: activity, sentinel: 'article table', split: 'ordinary', content: [...cells, line, 'Snapshot validation note 12', '1 approved'], wideShot: true },
  { label: 'activity-pr-files', path: '/activity?id=247&tab=files', responses: activity, sentinel: '.diff', split: 'ordinary', content: [file, line], targets: ['[role=tab]', '[aria-label="changed files"] a'], wideShot: true },
  { label: 'activity-operational', path: '/activity?id=247', responses: detailEvent('service_up', operational, { source: 'neenmachine', url: null }), sentinel: '.detail-panel article h2' },
  { label: 'activity-issue-comment', path: '/activity?id=247', responses: detailEvent('issue_comment', { ...pr, type: 'github_parent', context: { ...pr.context, type: 'issue', url: issueUrl }, conversation: { items: [{ state: null, id: 'comment', author: row.id, created_at: activityTime, body: markdown, event: true, kind: 'issue_comment', url: null }] } }, { url: `${issueUrl}#issuecomment-1` }), sentinel: '.detail-panel article .markdown table' },
  { label: 'activity-ticket-comment', path: '/activity?id=247', responses: detailEvent('ticket_commented', { type: 'neenmachine_ticket', url: activityTicketUrl, ticket, change: { type: 'comment', comment_id: ticketComment.id }, comments: [ticketComment] }, { source: 'neenmachine', url: activityTicketUrl }), sentinel: '.detail-panel .markdown table', content: [line] },
  { label: 'activity-artifact', path: '/activity?id=247', responses: { ...artifactResponses, ...detailEvent('artifact_uploaded', { ...operational, artifact_id: artifacts[0].id }, { source: 'neenmachine', url: `/artifacts/${artifacts[0].id}` }), [`/artifacts/api/files/${artifacts[0].id}`]: activityArtifact, [activityArtifact.raw_url]: { contentType: 'text/plain', body: activityPreview } }, sentinel: '.detail-panel .preview pre', content: [line] },
  { label: 'activity-files-fallback', path: '/activity?id=247&tab=files', responses: detailEvent('pr_opened', activityFilesFallback), sentinel: '.diff', content: ['diff cut at 300 lines.', 'binary file.', 'diff too large to show.', 'open the pull request to see the full diff.'] },
  { label: 'activity-no-files', path: '/activity?id=247&tab=files', responses: detailEvent('pr_opened', { ...pr, files: [] }), sentinel: '.detail-panel [role=tabpanel]', content: ['no changed files.'] },
  { label: 'activity-empty-description', path: '/activity?id=247', responses: detailEvent('pr_opened', { ...pr, body: null, checks: { ...pr.checks, total: 0 }, reviews: { ...pr.reviews, total: 0 }, conversation: { items: [] } }), sentinel: '.detail-panel [role=tabpanel]', content: ['no description.', 'no check runs.', 'no reviews yet.', 'no comments yet.'] },
  { label: 'activity-files-error', path: '/activity?id=247&tab=files', responses: detailEvent('pr_opened', { ...pr, files: null, problems: { files: 'rate_limit' } }), sentinel: '.detail-panel [role=tabpanel]', content: ['files are unavailable. GitHub rate limit reached.'] },
  { label: 'activity-detail-loading', path: '/activity?id=247', hold: '/activity/api/events/247/detail', responses: activity, sentinel: '.detail-panel [role=status]', content: ['loading details…'] },
  { label: 'activity-missing-parent', path: '/activity?id=247', responses: activityReply(404, 'GitHub object not found'), sentinel: '.detail-panel h3', content: ['pull request unavailable', 'open pull request on GitHub'] },
  { label: 'activity-upstream-error', path: '/activity?id=247', responses: activityReply(502, 'GitHub did not return this object'), sentinel: '.detail-panel [role=alert]', content: ['details are unavailable: github did not return this object.', 'retry'] },
  { label: 'activity-list', path: '/activity', responses: activity, sentinel: '.list-column .row', content: [title] },
  { label: 'home-services', path: '/', responses: home, sentinel: '.list-column .row', content: [service.name] },
  { label: 'home-service-detail', path: '/?id=archive-maintenance', responses: home, sentinel: '.detail-panel h2', split: 'ordinary' },
  { label: 'home-empty', path: '/', responses: { '/api/services': { ...home['/api/services'], services: [] } }, sentinel: 'main :text("no services yet")' },
  { label: 'home-error', path: '/', responses: { '/api/services': failed }, sentinel: 'main [role=alert]' },
  { label: 'agent-history', path: '/agent?history', responses: agent, sentinel: '[data-conversation]', content: [row.title, row.preview], wideShot: true },
  { label: 'agent-transcript', path: '/agent', responses: agent, sentinel: '.markdown table', content: [...cells, line], wideShot: true },
  { label: 'artifacts-root', path: '/artifacts', responses: artifactResponses, sentinel: 'main :text-is("Archive"):visible' },
  { label: 'artifacts-deep-finder', path: '/artifacts?folder=folder-4', responses: artifactResponses, sentinel: 'main a[href*="id="]', content: [folders.at(-1).name], wideShot: true },
  { label: 'artifacts-search', path: '/artifacts?q=snapshot&everywhere=1', responses: artifactResponses, sentinel: '.list-column .row', content: [artifacts[0].name] },
  { label: 'artifacts-preview', path: `/artifacts?folder=folder-4&id=${artifacts[0].id}`, responses: artifactResponses, sentinel: '.detail-panel .preview pre:visible', content: [line], wideShot: true },
  ...artifacts.map((artifact, i) => ({ label: `artifact-${artifact.kind}`, path: `/artifacts/${artifact.id}`, responses: artifactResponses,
    sentinel: ['main .preview pre', 'main .preview table', 'main .preview table', 'main .preview img'][i], content: [[line], cells, [...cells, line], [artifact.name]][i] })),
  { label: 'artifacts-search-detail', path: `/artifacts?q=snapshot&everywhere=1&id=${artifacts[0].id}`, responses: artifactResponses, sentinel: '.detail-panel .preview pre:visible', content: [line] },
  { label: 'artifacts-trash', path: '/artifacts?view=trash', responses: artifactResponses, sentinel: '.list-column .row', content: [artifactTrash.name] },
  { label: 'artifacts-trash-deep-link', path: '/artifacts/trash', sentinel: 'main h1:has-text("trash"), main h1:has-text("not found")',
    responses: { ...artifactResponses, '/artifacts/api/trash': collection([]), '/artifacts/api/files/trash': { status: 404, json: { detail: 'file not found' } } },
    setup: async (page) => {
      const heading = await page.locator('main h1').innerText()
      assert.match(heading, /\btrash\b/i, `expected Trash title at /artifacts/trash; observed generic route heading ${JSON.stringify(heading)}`)
      await page.getByText('trash is empty', { exact: true }).waitFor()
    } },
  { label: 'artifacts-trash-detail', path: `/artifacts?view=trash&id=${artifactTrash.id}`, responses: artifactResponses, sentinel: '.detail-panel h2' },
  { label: 'artifact-missing', path: '/artifacts/missing', responses: { '/artifacts/api/files/missing': absent }, sentinel: 'main :text("this file does not exist")' },
  { label: 'artifact-image-viewer', path: `/artifacts/${artifacts[3].id}`, responses: artifactResponses, sentinel: 'main .preview img', setup: page => page.locator('.preview-open').press('Enter'), settled: '[role=dialog] .viewer-stage' },
  { label: 'board-empty', path: '/board', responses: { '/board/api/boards': collection([]) }, sentinel: 'main :text-is("no boards yet.")', setup: page => page.locator('#board-title').fill(board.title) },
  { label: 'board-editor', path: boardPath, responses: editor, sentinel: '.board-connection.live', content: [board.title], wideShot: true, boardPresence: true },
  { label: 'board-history', path: boardPath, responses: editor, sentinel: '.board-canvas .excalidraw', setup: click('button', 'history'), settled: '[role=dialog] .board-history li', boardPresence: true },
  { label: 'board-loading', path: boardPath, responses: editor, hold: `${boardApi}/scene`, boardPresence: true, sentinel: '.board-loading' },
  { label: 'board-error', path: boardPath, responses: { [`${boardApi}/scene`]: failed }, boardPresence: true, sentinel: 'h1:text-is("board unavailable")' },
  { label: 'board-trashed', path: boardPath, responses: { [`${boardApi}/scene`]: { status: 410, json: { code: 'board_trashed', detail: 'board is in trash' } } }, boardPresence: true, sentinel: 'main :text("restore it from trash to keep working")' },
  { label: 'board-trash-error', path: '/board/trash', responses: { '/board/api/trash': failed }, sentinel: 'main [role=alert]' },
  { label: 'board-trash-empty', path: '/board/trash', responses: { '/board/api/trash': collection([]) }, sentinel: 'main :text("trash is empty")' },
  { label: 'board-index', path: '/board', responses: boards, sentinel: 'a[href="/board/' + board.id + '"]', content: [board.title] },
  { label: 'board-trash', path: '/board/trash', responses: boards, sentinel: '.board-trash-actions', content: [board.title] },
  { label: 'documents-setup', path: '/documents', responses: {}, sentinel: 'main h1:text-is("Documents")' },
  { label: 'health-retired', path: '/health', responses: health, sentinel: 'main article', setup: click('button', 'show retired'), settled: 'main article h2:text("fixture retired")' },
  { label: 'health-empty', path: '/health', responses: { '/api/machines': { machines: [] } }, sentinel: 'main :text("no reports yet")' },
  { label: 'health-error', path: '/health', responses: { '/api/machines': failed }, sentinel: 'main [role=alert]' },
  { label: 'health-machines', path: '/health', responses: health, sentinel: 'main article', wideShot: true },
  { label: 'pages-library-series-continue', path: '/pages', responses: pages, sentinel: `a[href="/pages/${publication.id}"]`, content: [seriesPart.title] },
  { label: 'pages-search', path: '/pages?q=Snapshot', responses: pages, sentinel: `a[href="/pages/${publication.id}"]`, content: [seriesPart.title] },
  { label: 'pages-filters', path: '/pages', responses: pages, sentinel: 'main button[aria-expanded]:visible', setup: page => page.getByRole('button', { name: 'filters', exact: true }).press('Enter'), settled: 'input[aria-label="search pages"]' },
  { label: 'pages-empty', path: '/pages', responses: { ...pages, '/artifacts/api/pages': [] }, sentinel: 'main :text("no published pages yet")' },
  { label: 'pages-error', path: '/pages', responses: { ...pages, '/artifacts/api/pages': failed }, sentinel: 'main [role=alert]' },
  { label: 'reader-loading', path: `/pages/${publication.id}`, responses: pages, hold: '/artifacts/api/pages', sentinel: '.page-reader[aria-busy]' },
  { label: 'reader-error', path: '/pages/missing', responses: { ...pages, '/artifacts/api/pages': failed }, sentinel: 'main :text("could not load this page")' },
  { label: 'reader-notes', path: `/pages/${publication.id}`, responses: pages, sentinel: '.page-reader iframe', setup: page => page.locator('.page-reader-notes').press('Enter'), settled: '.page-note', content: ['note line 13', ...anchorLabels], targets: ['.page-notes-compose [aria-pressed]'], wrappedTargets: true },
  { label: 'pages-reader', path: `/pages/${publication.id}`, responses: pages, sentinel: '.page-reader iframe', content: [seriesPart.title] },
  ...['conversations', 'joins', 'machines'].flatMap(view => [
    { label: `relay-${view}`, path: `/relay?view=${view}`, responses: populatedRelay, sentinel: '.list-column .row' },
    { label: `relay-${view}-detail`, path: `/relay?view=${view}`, responses: populatedRelay, sentinel: '.list-column .row', setup: selectRelay, settled: '.detail-panel h2' },
  ]),
  { label: 'relay-token-detail', path: `/relay?view=machines&id=t-${uid(6)}`, responses: populatedRelay, sentinel: '.detail-panel h2:text-is("pending enrollment")' },
  { label: 'relay-empty', path: '/relay', responses: relay, sentinel: 'main :text("no conversations yet")' },
  { label: 'relay-error', path: '/relay', responses: { ...relay, '/relay/api/admin/messages': failed }, sentinel: '.relay-feedback' },
  ...[['tickets', 'ARC-247', 'ARC'], ['projects', 'ARC', ''], ['docs', doc.id, 'ARC'], ].flatMap(([view, id, scope]) => {
    const path = `/tasks?view=${view}${scope ? `&project=${scope}` : ''}`
    return [
      { label: `tasks-${view}`, path, responses: tasks, sentinel: '.list-column .row' },
      { label: `tasks-${view}-detail`, path: `${path}&id=${id}`, responses: tasks, sentinel: '.detail-panel h2' },
    ]
  }),
  { label: 'tasks-project-arcs', path: '/tasks?view=projects&id=ARC', responses: tasks, sentinel: '.tasks-nested-list .row-title', content: [arc.title], arcRow: true },
  { label: 'tasks-arc-detail', path: `/tasks?view=projects&id=ARC&arc=${arc.id}`, responses: tasks, sentinel: '.detail-panel .markdown table' },
  { label: 'tasks-trash', path: '/tasks?view=trash', responses: tasks, sentinel: '.tasks-trash-body li' },
  // Tasks trash/detail in the matrix is the real keyboard-selected project batch, not a separate detail URL or body.
  { label: 'tasks-trash-project-batch', path: '/tasks?view=trash', responses: tasks, sentinel: `${batchSelector} h4`, setup: openTrashBatch,
    blockedRestore, content: [blockedMessage], targets: ['.tasks-trash-body li button'] },
  { label: 'tasks-edit', path: '/tasks?view=tickets&project=ARC&id=ARC-247', responses: tasks, sentinel: '.detail-panel .markdown table', setup: click('button', 'edit'), settled: '.detail-panel textarea' },
  { label: 'tasks-create', path: '/tasks?view=tickets&project=ARC&id=new', responses: tasks, sentinel: '#ticket-title:visible' },
  { label: 'tasks-history', path: '/tasks?view=history&project=ARC', responses: { ...tasks, '/tasks/api/tickets': { ...tasks['/tasks/api/tickets'], items: [{ ...ticket, status: 'done' }] } }, sentinel: '.list-column .row' },
  { label: 'tasks-ticket-detail', path: '/tasks?view=tickets&project=ARC&id=ARC-247', responses: tasks, sentinel: '.detail-panel .markdown table', content: [...cells, line], split: 'ordinary', wideShot: true },
  // These routes mount before their held query resolves. The router fallback is only transient.
  { label: 'home-pending', path: '/?id=archive-maintenance', hold: '/api/services', responses: home,
    sentinel: 'main.home [role=status]:text-is("loading home…")',
    setup: async page => {
      const dashboard = page.locator('main.home')
      const checking = dashboard.getByRole('button', { name: 'Checking…', exact: true })
      assert.ok(await checking.isVisible() && await checking.isDisabled(), 'Home keeps the busy check button visible and disabled')
      assert.ok(await dashboard.getByRole('heading', { name: 'Storage', exact: true }).isVisible(), 'Home keeps Storage visible while services load')
    } },
  { label: 'finder-pending', path: '/artifacts?id=66666666666666666666666666666666', hold: '/artifacts/api/files', responses: artifactResponses,
    sentinel: 'main.artifacts-browser:has([role=status]:text-is("loading files…"))' },
  ...[
    ['list-detail', '/activity?id=247', '/activity/api/events', '.skeleton-page'],
    ['chat', '/relay?id=archive', '/relay/api/admin/messages', '.skeleton-body'],
    ['tasks', '/tasks?view=tickets&id=ARC-247', '/tasks/api/tickets', '.skeleton-page'],
    ['trash', '/artifacts?view=trash&id=archive', '/artifacts/api/trash', '.skeleton-body'],
  ].map(([shape, path, hold, sentinel]) => ({ label: `skeleton-${shape}`, path, hold, sentinel, responses: { ...home, ...activity, ...artifactResponses, ...relay, ...tasks } })),
  { label: 'route-error', path: '/artifacts/error', responses: { '/artifacts/api/files/error': failed }, sentinel: 'main [role=alert]' },
  { label: 'not-found', path: '/width-fixture-not-found', responses: {}, sentinel: 'main h1:text-is("not found")' },
]

// Keep the proof tied to main's declarations, including named detail routes and the wildcard.
const main = await readFile(new URL('../src/main.tsx', import.meta.url), 'utf8')
const inventory = [...main.matchAll(/path: '(\/[^']*|\*)', (?:name|Component):/g)].map(([, path]) => ({ path }))
const representatives = ['home-services', 'activity-list', 'agent-transcript', 'artifacts-root', 'board-index',
  'documents-setup', 'health-machines', 'pages-library-series-continue', 'relay-conversations', 'tasks-tickets',
  'artifact-text', 'board-trash', 'board-editor', 'pages-reader', 'not-found', 'board-history']
const routeFor = fixture => matchRoutes(inventory, fixture.path)?.at(-1)?.route.path
assert.deepEqual(new Set(fixtures.filter(f => representatives.includes(f.label)).map(routeFor)), new Set(inventory.map(r => r.path)),
  'representative fixtures must cover every registered route in main.tsx')

const viewports = [{ width: 1440, height: 900 }, { width: 1920, height: 1080 }, { width: 390, height: 844 }]

async function inspect(page, fixture, viewport, engine) {
  const findings = await page.evaluate(async ({ fixture, viewport }) => {
    await document.fonts.ready
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
    const excluded = '[hidden], [inert], [aria-hidden="true"], .sr-only, [data-base-ui-focus-guard], [data-dialog-edge]'
    const visible = el => {
      if (el.closest(excluded) || !el.getClientRects().length || getComputedStyle(el).visibility !== 'visible') return false
      const style = getComputedStyle(el)
      return !(style.position === 'absolute' && el.clientWidth <= 1 && el.clientHeight <= 1 &&
        (/^rect\((0|1)px, \1px, \1px, \1px\)$/.test(style.clip) || style.clipPath === 'inset(50%)'))
    }
    const root = [document.documentElement, document.body]
    const elements = [...new Set([...root, ...document.querySelectorAll('*')])].filter(el => el instanceof HTMLElement && (root.includes(el) || visible(el)))
    const boxes = elements.filter(el => root.includes(el) || /^(auto|scroll|hidden|clip)$/.test(getComputedStyle(el).overflowX) || el.matches('pre, table, td, th'))
    const findings = []
    const evidence = el => ({
      selector: el.localName + (el.id ? `#${el.id}` : '') + [...el.classList].slice(0, 5).map(c => `.${CSS.escape(c)}`).join(''),
      overflow: getComputedStyle(el).overflowX, client: el.clientWidth, scroll: el.scrollWidth,
      text: el.textContent?.trim().replace(/\s+/g, ' ').slice(0, 100),
    })
    if (fixture.label.startsWith('activity-') && document.querySelector('.activity .detail-panel')) {
      const panel = document.querySelector('.activity .detail-panel')
      for (const el of [panel, ...elements.filter(el => panel.contains(el) && el !== panel)]) {
        const before = el.scrollTop
        el.scrollTop = el.scrollHeight
        if ((el !== panel && el.scrollTop > before) || (el === panel && fixture.label === 'activity-artifact' && el.scrollTop === before)) {
          findings.push({ assertion: 'only the Activity detail column can scroll vertically', ...evidence(el), clientHeight: el.clientHeight, scrollHeight: el.scrollHeight, moved: el.scrollTop - before })
        }
        el.scrollTop = before
      }
    }
    for (const el of boxes) {
      if (el.scrollWidth > el.clientWidth) findings.push({ assertion: 'no horizontal overflow', ...evidence(el) })
      for (const left of [10000, -10000]) {
        const before = el.scrollLeft
        el.scrollLeft = left
        if (el.scrollLeft !== before) findings.push({ assertion: 'horizontal scrollLeft must not move', ...evidence(el) })
        el.scrollLeft = before
      }
      const style = getComputedStyle(el)
      if (!root.includes(el) && ['hidden', 'clip'].includes(style.overflowY) && el.scrollHeight > el.clientHeight) {
        findings.push({ assertion: 'vertical overflow must be scrollable', ...evidence(el), clientHeight: el.clientHeight, scrollHeight: el.scrollHeight })
      }
    }
    for (const el of elements.filter(el => el.matches('.markdown p, .markdown ul, .markdown ol, .markdown blockquote') && !el.closest('td, th'))) {
      const probe = document.createElement('span')
      probe.style.cssText = 'position:absolute;visibility:hidden;width:75ch'
      probe.style.font = getComputedStyle(el).font
      el.append(probe)
      const max = probe.getBoundingClientRect().width
      probe.remove()
      if (el.getBoundingClientRect().width > max + 2) findings.push({ assertion: 'prose at most 75ch', ...evidence(el), max })
    }
    for (const text of fixture.content ?? []) {
      if (!document.body.innerText.includes(text)) findings.push({ assertion: 'full fixture text remains rendered', text })
    }
    const lines = el => {
      const range = document.createRange()
      range.selectNodeContents(el)
      return [...range.getClientRects()]
    }
    if (fixture.label === 'artifact-image-viewer' && viewport.width === 390) {
      const name = document.querySelector('.viewer-name')
      const bar = document.querySelector('.viewer-bar').getBoundingClientRect()
      const stage = document.querySelector('.viewer-stage').getBoundingClientRect()
      const contained = rect => rect.top >= bar.top && rect.bottom <= bar.bottom && rect.left >= bar.left && rect.right <= bar.right
      const textLines = lines(name)
      if (textLines.length < 2 || !contained(name.getBoundingClientRect()) || textLines.some(line => !contained(line)) || bar.bottom > stage.top) {
        findings.push({ assertion: 'full wrapped viewer filename fits in the bar above the stage', bar: bar.toJSON(), name: name.getBoundingClientRect().toJSON(), stage: stage.toJSON() })
      }
    }
    if (fixture.arcRow && viewport.width === 390) {
      const title = document.querySelector('.tasks-nested-list .row-title')
      const box = title.getBoundingClientRect()
      const textLines = lines(title)
      if (textLines.length < 3 || textLines.some(line => line.bottom > box.bottom + 1) ||
          title.nextElementSibling.getBoundingClientRect().top < box.bottom) {
        findings.push({ assertion: 'full arc title reflows above status and progress', ...evidence(title) })
      }
    }
    for (const selector of fixture.targets ?? []) {
      const targets = elements.filter(el => el.matches(selector))
      if (!targets.length) findings.push({ assertion: 'fixture targets are visible', selector })
      for (const el of targets) {
        const box = el.getBoundingClientRect()
        const textLines = lines(el)
        const minimum = viewport.width === 390 ? 44 : 40
        if (box.width < minimum || box.height < minimum || textLines.some(line =>
          line.top < box.top - 1 || line.bottom > box.bottom + 1 || line.left < box.left - 1 || line.right > box.right + 1) ||
          fixture.wrappedTargets && viewport.width === 390 && textLines.length < 2) {
          findings.push({ assertion: 'full label fits its normal hit target', ...evidence(el), width: box.width, height: box.height })
        }
      }
    }
    if (fixture.label === 'board-editor') {
      const minimum = viewport.width === 390 ? 44 : 40
      const zoom = document.querySelector('.board-zoom')?.getBoundingClientRect()
      for (const label of ['Undo', 'Redo']) {
        const button = document.querySelector(`.board-canvas .excalidraw button[aria-label="${label}"]`)
        const container = button?.closest('.undo-redo-buttons')
        const box = button?.getBoundingClientRect()
        const shown = Boolean(button && (!container || getComputedStyle(container).display !== 'none') && getComputedStyle(button).display !== 'none' && getComputedStyle(button).visibility === 'visible' && box.width > 0 && box.height > 0)
        if (!shown) {
          findings.push({ assertion: `board ${label} control must be visible inside viewport`, label, box: box?.toJSON() ?? null })
          continue
        }
        if (box.width + 0.01 < minimum || box.height + 0.01 < minimum) {
          findings.push({ assertion: `board ${label} meets minimum target size`, label, minimum, width: box.width, height: box.height })
        }
        if (box.left < -0.5 || box.top < -0.5 || box.right > viewport.width + 0.5 || box.bottom > viewport.height + 0.5) {
          findings.push({ assertion: `board ${label} fits inside viewport`, label, viewport, box: box.toJSON() })
        }
        if (zoom && box.left < zoom.right - 0.5 && box.right > zoom.left + 0.5 && box.top < zoom.bottom - 0.5 && box.bottom > zoom.top + 0.5) {
          findings.push({ assertion: `board ${label} must not overlap zoom controls`, label, box: box.toJSON(), zoom: zoom.toJSON() })
        }
      }
    }
    if (fixture.split) {
      const panel = document.querySelector('.detail-panel')
      const column = panel?.closest('.list-detail')?.querySelector('.list-column')
      const expected = viewport.width === 390 ? [390] : viewport.width === 1440 ? [674, 450] : [896, 608]
      const actual = [panel?.getBoundingClientRect().width, ...(expected.length === 2 ? [column?.getBoundingClientRect().width] : [])]
      if (actual.some((width, i) => width == null || Math.abs(width - expected[i]) > 2)) {
        findings.push({ assertion: 'detail/list allocation', expected, actual })
      }
      if (viewport.width === 390 && panel?.getBoundingClientRect().left !== 0) findings.push({ assertion: 'detail sheet covers viewport' })
    }
    return findings
  }, { fixture: { label: fixture.label, content: fixture.content, split: fixture.split, arcRow: fixture.arcRow, targets: fixture.targets, wrappedTargets: fixture.wrappedTargets }, viewport })
  // Playwright cannot send wheel input to mobile WebKit. The DOM and scrollLeft checks above still run.
  if (engine !== 'webkit' || viewport.width !== 390) {
    const position = () => page.evaluate(() => [scrollX, ...[...document.querySelectorAll('*')].map(el => el.scrollLeft)])
    const before = await position()
    await page.mouse.move(viewport.width - 80, viewport.height / 2)
    await page.mouse.wheel(900, 0)
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
    const after = await position()
    if (after.some((left, i) => left !== 0 && left !== before[i])) findings.push({ assertion: 'horizontal wheel must not move scrollLeft' })
  }
  if (fixture.label === 'pages-reader') await inspectKitScrollCue(page, viewport, engine, findings)
  return findings
}

async function inspectKitScrollCue(page, viewport, engine, findings) {
  const handle = await page.locator('.page-reader iframe').elementHandle()
  const frame = await handle?.contentFrame()
  if (!frame) {
    findings.push({ assertion: 'pages-reader iframe must load kit document' })
    return
  }
  await frame.locator('#kit-table-wide').waitFor({ timeout: 3500 })
  await frame.evaluate(async () => {
    await document.fonts.ready
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
  })
  const runCheck = (forced) => frame.evaluate(async ({ forced, mobile }) => {
    const raf2 = () => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
    const ids = ['kit-table-wide', 'kit-table-narrow', 'kit-scroll-wide', 'kit-scroll-narrow', 'kit-pre-wrap', 'kit-pre-nowrap', 'kit-codeblock-pre', 'kit-scroll-pre', 'kit-pre-in-scroll']
    for (const id of ids) {
      const el = document.getElementById(id)
      if (el) el.scrollLeft = 0
    }
    await raf2()
    const issues = []
    if (document.documentElement.scrollWidth > document.documentElement.clientWidth) {
      issues.push({ assertion: 'kit document must not overflow horizontally', forced, scrollWidth: document.documentElement.scrollWidth, clientWidth: document.documentElement.clientWidth })
    }
    const wideTable = document.getElementById('kit-table-wide')
    const narrowTable = document.getElementById('kit-table-narrow')
    const wideStyle = getComputedStyle(wideTable)
    if (wideStyle.display !== 'block' || wideStyle.containerType !== 'inline-size') {
      issues.push({ assertion: 'table.text must keep block inline-size container', forced, display: wideStyle.display, containerType: wideStyle.containerType })
    }
    const cap = wideTable.querySelector('caption')?.getBoundingClientRect()
    const head = wideTable.querySelector('thead')?.getBoundingClientRect()
    if (!cap || !head || cap.width <= 0 || cap.height <= 0 || cap.bottom > head.top + 1) {
      issues.push({ assertion: 'table.text caption must stay above thead', forced, cap: cap?.toJSON() ?? null, head: head?.toJSON() ?? null })
    }
    const narrowHead = narrowTable.querySelector('thead')?.getBoundingClientRect()
    if (!narrowHead || narrowHead.width < narrowTable.clientWidth - 2) {
      issues.push({ assertion: 'non-overflowing table.text must span container width', forced, theadWidth: narrowHead?.width ?? 0, clientWidth: narrowTable.clientWidth })
    }
    const hasCue = (el) => {
      const s = getComputedStyle(el)
      if (forced) {
        return s.maskImage === 'none' && s.borderRightStyle === 'dashed' && parseFloat(s.borderRightWidth) >= 1 && s.borderRightColor !== 'rgba(0, 0, 0, 0)'
      }
      return s.maskImage !== 'none' && /gradient\(/i.test(s.maskImage)
    }
    const expectMobileOverflow = new Set(['kit-table-wide', 'kit-scroll-wide', 'kit-pre-nowrap', 'kit-codeblock-pre', 'kit-scroll-pre'])
    for (const id of ids) {
      const el = document.getElementById(id)
      const overflows = el.scrollWidth > el.clientWidth + 1
      if (mobile && overflows !== expectMobileOverflow.has(id)) {
        issues.push({ assertion: 'unexpected mobile overflow fixture geometry', id, forced, overflows, clientWidth: el.clientWidth, scrollWidth: el.scrollWidth })
      }
      const startStyle = getComputedStyle(el)
      if (startStyle.scrollbarWidth === 'none') {
        issues.push({ assertion: 'kit scroller must not suppress scrollbars', id, forced, scrollbarWidth: startStyle.scrollbarWidth })
      }
      if (forced && startStyle.maskImage !== 'none') {
        issues.push({ assertion: 'forced-colors must not apply mask fade', id, maskImage: startStyle.maskImage })
      }
      if (!overflows) {
        if (hasCue(el)) issues.push({ assertion: 'non-overflowing scroller must not show right-edge scroll cue', id, forced, maskImage: startStyle.maskImage, borderRight: `${startStyle.borderRightWidth} ${startStyle.borderRightStyle} ${startStyle.borderRightColor}` })
        continue
      }
      if (!hasCue(el)) {
        issues.push({ assertion: 'overflowing scroller must show right-edge scroll cue at start', id, forced, maskImage: startStyle.maskImage, borderRight: `${startStyle.borderRightWidth} ${startStyle.borderRightStyle} ${startStyle.borderRightColor}` })
        continue
      }
      const startClientWidth = el.clientWidth
      el.scrollLeft = el.scrollWidth
      await raf2()
      const endStyle = getComputedStyle(el)
      if (el.scrollLeft <= 0 || hasCue(el)) {
        issues.push({ assertion: 'right-edge scroll cue must clear when scrolled to end', id, forced, scrollLeft: el.scrollLeft, maskImage: endStyle.maskImage, borderRight: `${endStyle.borderRightWidth} ${endStyle.borderRightStyle} ${endStyle.borderRightColor}` })
      }
      if (el.clientWidth !== startClientWidth) {
        issues.push({ assertion: 'clearing scroll cue must not shift clientWidth', id, forced, startClientWidth, endClientWidth: el.clientWidth })
      }
      if (forced && id === 'kit-pre-nowrap' && endStyle.borderRightStyle !== 'solid') {
        issues.push({ assertion: 'forced-colors pre must keep solid border at scroll end', id, borderRight: `${endStyle.borderRightWidth} ${endStyle.borderRightStyle} ${endStyle.borderRightColor}` })
      }
      el.scrollLeft = 0
      await raf2()
      if (!hasCue(el)) {
        issues.push({ assertion: 'right-edge scroll cue must return when scrolled back to start', id, forced, maskImage: getComputedStyle(el).maskImage })
      }
    }
    return issues
  }, { forced, mobile: viewport.width === 390 })

  findings.push(...await runCheck(false))
  if (viewport.width === 390) {
    const table = frame.locator('#kit-table-wide')
    await table.press('ArrowRight')
    await table.press('ArrowRight')
    await frame.waitForFunction(() => document.getElementById('kit-table-wide').scrollLeft > 0, undefined, { timeout: 1000 }).catch(() => {})
    const kbd = await frame.evaluate(() => {
      const el = document.getElementById('kit-table-wide')
      const style = getComputedStyle(el)
      const scrolled = el.scrollLeft
      const focusVisible = el.matches(':focus-visible')
      el.scrollLeft = 0
      return { focused: document.activeElement === el, focusVisible, outlineStyle: style.outlineStyle, outlineWidth: style.outlineWidth, scrolled }
    })
    if (!kbd.focused || kbd.scrolled <= 0 || (kbd.focusVisible && (kbd.outlineStyle === 'none' || parseFloat(kbd.outlineWidth) < 2))) {
      findings.push({ assertion: 'table.text must keep keyboard focus, visible outline, and ArrowRight scrolling', ...kbd })
    }
    await page.emulateMedia({ forcedColors: 'active' })
    try {
      const forcedActive = await frame.evaluate(() => matchMedia('(forced-colors: active)').matches)
      if (forcedActive) {
        findings.push(...await runCheck(true))
      } else if (engine === 'chromium') {
        findings.push({ assertion: 'chromium must activate forced-colors emulation' })
      }
    } finally {
      await page.emulateMedia({ forcedColors: 'none' })
    }
  }
}

export async function stubBoardWatch(page) {
  // Route fulfillment closes its body immediately; the real watch must stay attached while the scene loads.
  await page.addInitScript(({ path, snapshot }) => {
    const fetch = window.fetch.bind(window)
    window.fetch = (input, options) => {
      if (typeof input !== 'string' || new URL(input, location.origin).pathname !== path) return fetch(input, options)
      const body = new ReadableStream({ start(controller) {
        controller.enqueue(new TextEncoder().encode(`event: snapshot\ndata: ${JSON.stringify(snapshot)}\n\n`))
        options.signal.addEventListener('abort', () => { try { controller.close() } catch {} }, { once: true })
      } })
      return Promise.resolve(new Response(body, { headers: { 'content-type': 'text/event-stream' } }))
    }
  }, { path: `${boardApi}/watch`, snapshot: { cursor: 0, title: board.title, presence: [] } })
}

// Use the sweep's existing browser, serially. Each state gets a fresh navigation history and storage.
export async function assertRouteWidths(browser, engine, base) {
  const failures = []
  const directory = process.env.SWEEP_WIDTH_SCREENSHOTS
  if (directory) await mkdir(directory, { recursive: true })
  let cases = 0
  const selected = fixtures.filter(fixture => !process.env.SWEEP_WIDTH_PREFIX || fixture.label.startsWith(process.env.SWEEP_WIDTH_PREFIX))
  assert.ok(selected.length, 'width fixture selection must not be empty')
  for (const fixture of selected) for (const viewport of viewports) for (const colorScheme of ['light', 'dark']) {
    const label = `${engine} ${viewport.width}x${viewport.height} ${colorScheme} ${fixture.label} ${fixture.path}`
    const mobile = viewport.width === 390
    const context = await browser.newContext({ viewport, colorScheme, hasTouch: mobile, isMobile: mobile, serviceWorkers: 'block', reducedMotion: 'reduce' })
    let page
    const requests = []
    try {
      await context.route('**/*', async route => {
        const request = route.request()
        const url = new URL(request.url())
        if (url.origin !== new URL(base).origin) return route.abort()
        // The editor needs a local synthetic presence handshake; nothing is forwarded.
        if (fixture.boardPresence && url.pathname === `${boardApi}/presence` && request.method() === 'POST') {
          return route.fulfill({ json: { presence_id: presence.presence_id, cursor: 0, presence } })
        }
        if (fixture.boardPresence && url.pathname === `${boardApi}/presence/${presence.presence_id}`) {
          if (request.method() === 'PATCH') return route.fulfill({ json: presence })
          if (request.method() === 'DELETE') return route.fulfill({ status: 204 })
        }
        if (url.pathname === `/artifacts/api/pages/${publication.id}` && request.method() === 'PATCH' && request.postDataJSON()?.opened === true) {
          return route.fulfill({ json: { ...seriesPart, url: new URL(readerPath, url).href } })
        }
        if (fixture.blockedRestore === url.pathname && request.method() === 'POST') {
          return route.fulfill({ status: 409, json: { code: 'project_in_trash', detail: blockedMessage } })
        }
        if (request.method() !== 'GET') {
          requests.push(`unexpected mutation ${request.method()} ${url.pathname}`)
          return route.abort()
        }
        if (url.pathname === fixture.hold) return
        const reply = fixture.responses[url.pathname] ?? (url.pathname === '/api/services' ? home['/api/services'] : undefined)
        if (typeof reply === 'function') return route.fulfill(reply(url))
        if (reply) return route.fulfill(('contentType' in reply || 'json' in reply || typeof reply.status === 'number') ? reply : { json: reply })
        if (url.pathname.includes('/api/')) {
          requests.push(`unhandled GET ${url.pathname}`)
          return route.fulfill({ status: 404, json: { error: 'no fixture response' } })
        }
        return route.continue()
      })
      page = await context.newPage()
      page.setDefaultTimeout(3500)
      if (fixture.boardPresence) await stubBoardWatch(page)
      await page.goto(new URL(fixture.path, base).href, { waitUntil: 'domcontentloaded', timeout: 10000 })
      await page.locator(fixture.sentinel).first().waitFor({ timeout: 3500 })
      await fixture.setup?.(page)
      if (fixture.settled) await page.locator(fixture.settled).first().waitFor({ timeout: 3500 })
      // Wait for every async Markdown parse in the text worker (e.g. a PR description plus all comments)
      // to settle before inspecting full-text, prose-measure, and overflow assertions.
      await page.waitForFunction(() => !document.querySelector('.markdown[aria-busy="true"]'), undefined, { timeout: 3500 })
      if (fixture.label === 'reader-notes') assert(await page.locator('.page-note-text').evaluate(el => el.scrollHeight === el.clientHeight), 'note line 13 must not be clamped')
      if (directory) {
        await page.evaluate(() => document.fonts.ready)
        if (fixture.label.startsWith('activity-') && viewport.width === 1920) {
          const geometry = await page.evaluate(() => Object.fromEntries(['.activity', '.list-column', '.detail-panel', '.preview pre', '.diff'].flatMap(selector => {
            const node = document.querySelector(selector)
            return node ? [[selector, { width: node.clientWidth, height: node.clientHeight, scrollWidth: node.scrollWidth, scrollHeight: node.scrollHeight }]] : []
          })))
          console.log(`geometry ${label} ${JSON.stringify(geometry)}`)
        }
      }
      if (directory && representatives.includes(fixture.label) && viewport.width !== 1920) {
        await page.screenshot({ path: join(directory, `${engine}-${viewport.width}-${colorScheme}-${fixture.label}.png`), animations: 'disabled', timeout: 5000 })
      }
      failures.push(...(await inspect(page, fixture, viewport, engine)).map(finding => `${label}: ${JSON.stringify(finding)}`))
      cases++
    } catch (error) {
      const text = await page?.locator('main').first().innerText({ timeout: 250 }).catch(() => '')
      failures.push(`${label}: ${error.message}\nrendered: ${text?.slice(0, 350)}`)
    } finally {
      failures.push(...requests.map(request => `${label}: ${request}`))
      await context.close()
    }
  }
  assert.ok(!failures.length, `route width gate (${cases} rendered cases):\n${failures.join('\n')}`)
  console.log(`PASS ${engine} route width gate: ${cases} rendered cases`)
}

export { activity, agent, artifactResponses, board, boardApi, boardPath, boards, editor, folders, home, presence, tasks }
