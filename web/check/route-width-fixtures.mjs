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
  '/activity/api/sources': { sources: ['github', 'linear', 'neenmachine', 'slack', 'email', 'calendar'].map(name => ({ name, status: 'never', last_polled_at: null, last_success_at: null, error: null })), kinds: { github: ['pr_opened'], linear: [], neenmachine: [], slack: [], email: [], calendar: [] } },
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
const documentRow = {
  id: `doc_${'d'.repeat(32)}`, state: 'needs_review', review_state: 'pending', version: 1, source_kind: 'web', mime: 'image/png',
  ciphertext_size: 2048, created_at: now, updated_at: now, deleted_at: null, last_error_code: null, has_text: true,
  display_name: `Fixture lease agreement ${'renewal '.repeat(12)}`.trim(), category: 'lease', tags: ['fixture'], issue_date: '2025-01-15',
  expiry_date: '2027-06-30', tax_year: null, confirmations: { category: false, issue_date: true, expiry_date: false, tax_year: false },
  reminders_enabled: true, needs_review: true, confidence: 0.55, page_count: 1, snippet: null,
}
const documentDetail = {
  ...Object.fromEntries(Object.entries(documentRow).filter(([key]) => !['display_name', 'category', 'tags', 'issue_date', 'expiry_date', 'tax_year', 'confirmations', 'reminders_enabled', 'needs_review', 'confidence', 'page_count', 'snippet'].includes(key))),
  job_state: 'done', job_attempts: 1,
  metadata: {
    display_name: documentRow.display_name, category: 'lease', tags: ['fixture'], issue_date: '2025-01-15', expiry_date: '2027-06-30', tax_year: null,
    confirmations: documentRow.confirmations, reminders_enabled: true, confidence: 0.55, category_confidence: 0.55, ocr_confidence: 0.9,
    needs_review: true, reasons: ['low_category_confidence'], candidates: [{ category: 'lease', score: 8 }, { category: 'insurance', score: 6 }],
    rules_version: 'fixture', ocr: null,
  },
}
const documents = {
  '/documents/api/documents': { items: [documentRow, { ...documentRow, id: `doc_${'e'.repeat(32)}`, state: 'ready', review_state: 'reviewed', needs_review: false, display_name: 'Fixture passport' }], limit: 50, has_more: false, next_cursor: null, candidates_truncated: false },
  [`/documents/api/documents/${documentRow.id}`]: documentDetail,
  [`/documents/api/documents/${documentRow.id}/raw`]: { contentType: 'image/png', body: Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=', 'base64') },
}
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
const kitFonts = Object.fromEntries(await Promise.all(['Regular-ui', 'Regular', 'Medium-ui', 'Medium'].map(async name => {
  const body = await readFile(new URL(`../kit/v2/fonts/IoskeleyMono-${name}.woff2`, import.meta.url))
  return [`/_kit/v2/fonts/IoskeleyMono-${name}.woff2`, { contentType: 'font/woff2', headers: { 'access-control-allow-origin': 'null' }, body }]
})))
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
    <pre id="kit-pre-nowrap" style="white-space:pre"><code>${line}</code></pre>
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
const zoomNotes = [
  { id: 5, page_id: publication.id, version: 1, section: 'overview', media: null, at: null, body: 'Verify section heading spacing and anchor alignment.', author: 'reader', created_at: now, status: 'open', resolved_at: null, resolved_by: null, resolved_version: null },
  { id: 4, page_id: publication.id, version: 1, section: 'proof', media: null, at: null, body: 'Clarify the base case assumption before the induction step.', author: 'reader', created_at: now, status: 'open', resolved_at: null, resolved_by: null, resolved_version: null },
  { id: 3, page_id: publication.id, version: 1, section: 'relative-time-boundary-and-row-height', media: 'clip', at: 72.5, body: 'Long author note with realistic body text to verify zoomed sheet scroll room.', author: 'notes.longsurname@example.org', created_at: now, status: 'open', resolved_at: null, resolved_by: null, resolved_version: null },
  { id: 2, page_id: publication.id, version: 1, section: 'summary', media: null, at: null, body: 'Check dark mode border contrast on the notes list.', author: 'reader', created_at: now, status: 'open', resolved_at: null, resolved_by: null, resolved_version: null },
  { id: 1, page_id: publication.id, version: 1, section: null, media: null, at: null, body: 'Whole page review pass complete.', author: 'reader', created_at: now, status: 'open', resolved_at: null, resolved_by: null, resolved_version: null },
]
const zoomPublication = { ...seriesPart, progress: { section: 'overview', media: { clip: 72 } } }
const pages = {
  '/artifacts/api/pages': request => ({ json: (request.searchParams.has('q') ? [{ ...seriesPart, match: { at: null, snippet: [{ text: `Snapshot ${url}`, hit: true }] } }] : [seriesPart, secondPart]).map(part => ({ ...part, url: new URL(readerPath, request).href })) }),
  [`/artifacts/api/pages/${publication.id}`]: request => ({ json: { ...seriesPart, url: new URL(readerPath, request).href } }),
  '/artifacts/api/page-notes': { notes: [readerNote], next_after: 1, has_more: false, reset_required: false },
  [readerPath]: { contentType: 'text/html; charset=utf-8', body: readerHtml },
  '/_kit/v2/nm-page.css': { contentType: 'text/css; charset=utf-8', headers: { 'access-control-allow-origin': 'null' }, body: kitCss },
  ...kitFonts,
}
const zoomPages = {
  ...pages,
  '/artifacts/api/pages': request => ({ json: [zoomPublication, secondPart].map(part => ({ ...part, url: new URL(readerPath, request).href })) }),
  [`/artifacts/api/pages/${publication.id}`]: request => ({ json: { ...zoomPublication, url: new URL(readerPath, request).href } }),
  '/artifacts/api/page-notes': { notes: zoomNotes, next_after: 5, has_more: false, reset_required: false },
}
const relay = Object.fromEntries(['messages', 'joins', 'machines', 'enrollment-tokens'].map(name => [`/relay/api/admin/${name}`, { items: [], next_cursor: null }]))
const health = { '/api/machines': { machines: healthFixture().map(machine => ({ ...machine, name: `${machine.name} archive-${digest}` })) } }
const mediaCandidateId = uid(18)
const mediaDetail = {
  id: mediaCandidateId,
  display_name: `synthetic_harbor_cut_${digest.slice(0, 12)}.mkv`,
  state: 'review',
  location: 'review',
  version: 3,
  parsed_title: 'Synthetic Harbor Cut',
  parsed_year: null,
  proposed_title: null,
  proposed_year: null,
  review_reason: 'year_missing',
  proposed_target: null,
  can_manual_import: true,
  file_count: 2,
  files_truncated: false,
  total_bytes: 4_500_000_000,
  files: [
    { kind: 'video', name: `synthetic_harbor_cut_${digest.slice(0, 12)}.mkv`, size: 4_499_900_000, capture_phase: 'captured' },
    { kind: 'subtitle', name: `synthetic_harbor_cut_${digest.slice(0, 12)}.en.srt`, size: 100_000, capture_phase: 'captured' },
  ],
  plan: null,
  import_record: null,
  deliveries: [],
  delivery_state: 'none',
  first_seen_at: now,
  stable_since: now,
  updated_at: now,
}
const mediaRow = (id, title, year, state, issue, link, files = 2, extra = {}) => ({
  id, title, year, state, issue, version: 1, can_remove: true, file_count: files, total_bytes: 4_500_000_000,
  link_state: state === 'imported' ? (link ? 'ready' : 'pending') : null, jellyfin_url: link,
  folder: null, imported_at: null, files: [], files_truncated: false, delivery_problems: [], ...extra,
})
// An imported row has no pane: its folder, files, and failed deliveries are on the row itself.
const archiveTitle = `The Long Archive ${digest.slice(0, 48)}`
const archiveFolder = `Movies/${archiveTitle} (2011)`
const archiveSubtitle = `the_long_archive_${digest.slice(0, 96)}.en.srt`
const nextRetry = new Date(Date.now() + 30 * 60_000).toISOString()
const mediaRowProblems = [
  'Jellyfin library refresh: Published folder could not be verified · next retry in',
  'Timeline post: Timeline rejected the post payload · next retry in',
]
const mediaLibrary = {
  review: { items: [mediaRow(mediaCandidateId, `Synthetic Harbor Cut ${digest.slice(0, 40)}`, null, 'review', 'year_missing', null)], next_after: null },
  library: { items: [
    mediaRow(uid(21), `harbor_cut_upload_${digest.slice(0, 40)}.mkv`, null, 'waiting', null, null, 1),
    mediaRow(uid(19), 'Night Train', 1998, 'importing', null, null, 2, {
      folder: 'Movies/Night Train (1998)',
      files: [{ kind: 'video', name: 'night.train.1998.mkv' }, { kind: 'subtitle', name: 'night.train.1998.en.srt' }],
    }),
    mediaRow(uid(20), archiveTitle, 2011, 'imported', null, 'https://jellyfin.example.invalid/web/#/details?id=abc', 2, {
      folder: archiveFolder,
      imported_at: now,
      files: [{ kind: 'video', name: `${archiveTitle} (2011).mkv` }, { kind: 'subtitle', name: archiveSubtitle }],
      delivery_problems: [
        { kind: 'jellyfin_refresh', code: 'destination_mismatch', next_attempt_at: nextRetry },
        { kind: 'timeline_post', code: 'timeline_rejected', next_attempt_at: nextRetry },
      ],
    }),
  ], next_after: null },
  jellyfin_home_url: 'https://jellyfin.example.invalid/web/',
}
const mediaReady = { root: { readiness: 'ready', reason: null }, capacity: { state: 'ready', free_bytes: 1e12, reserve_bytes: 2e11 }, jellyfin: { state: 'reachable', web_url_state: 'configured' } }
// Served fresh: the scene asserts "Imported just now", and a long sweep outlives a fixed time.
const mediaLibraryNow = () => ({ json: { ...mediaLibrary, library: { ...mediaLibrary.library,
  items: mediaLibrary.library.items.map(item => item.imported_at ? { ...item, imported_at: new Date().toISOString() } : item) } } })
const mediaResponses = {
  '/media/api/library': mediaLibraryNow,
  '/media/api/status': mediaReady,
  [`/media/api/candidates/${mediaCandidateId}`]: mediaDetail,
}
// File names with no break opportunity next to each kind chip.
const mediaChipDetail = { ...mediaDetail, files: mediaDetail.files.map(f => ({ ...f, name: `${f.kind}_${digest.slice(0, 120)}.${f.kind === 'video' ? 'mkv' : 'en.srt'}` })) }
const absent = { status: 404, json: { detail: 'fixture not found' } }
const failed = { status: 503, json: { detail: 'fixture unavailable' } }
const mcpClient = { id: uid(7), name: `client-${digest.slice(0, 26)}`, loopback: true, enrolled: false, login_bound: false, grants: { '*': 'read', exa: 'write' }, created_at: now, enrolled_at: null, last_used_at: null, revoked_at: null }
const mcpResponses = {
  '/mcp/api/admin/servers': { servers: { exa: { valid: true, state: 'ready', tools: 2, built_at: now }, github: { valid: true, state: 'credential_unavailable', tools: 41, built_at: now }, linear: { valid: false, state: 'invalid', tools: 0 } } },
  '/mcp/api/admin/clients': { clients: [mcpClient] },
  '/mcp/api/admin/calls': { calls: [{ id: 1, at: now, client_id: mcpClient.id, server: 'github', tool: `search_${digest.slice(0, 40)}`, class: 'read', outcome: 'upstream_error', ms: 60000, bytes_in: 120, bytes_out: 4096 },
    { id: 2, at: now, client_id: mcpClient.id, server: 'github', tool: `github__${digest.slice(0, 40)}`, class: 'unknown', outcome: 'unknown_tool', ms: 0, bytes_in: 90, bytes_out: 0 }] },
}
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
    `${projectBatch.key} · ${projectBatch.title}`, `${trashProject.name} (${trashProject.key})`,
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

const timelineProfile = {
  handle: 'alpha',
  display_name: 'Alpha Agent',
  bio: 'Synthetic timeline profile bio for width checks.',
  avatar_artifact_id: null,
  avatar_url: null,
  version: 1,
  created_at: now,
  updated_at: now,
}
const timelineProfileSummary = {
  handle: timelineProfile.handle,
  display_name: timelineProfile.display_name,
  avatar_artifact_id: null,
  avatar_url: null,
}
const timelineParentId = 'a'.repeat(32)
const timelinePostId = 'b'.repeat(32)
const timelineReplyId = 'c'.repeat(32)
const timelineParentPost = {
  id: timelineParentId,
  profile: timelineProfileSummary,
  body: 'Parent update for timeline route width checks.',
  links: [],
  media: [],
  reply_to: null,
  created_at: now,
}
const timelinePost = {
  id: timelinePostId,
  profile: timelineProfileSummary,
  body: 'Combined timeline status update with an explicit link.',
  links: ['https://example.invalid/timeline/1'],
  media: [],
  reply_to: {
    id: timelineParentId,
    profile: timelineProfileSummary,
    body: timelineParentPost.body,
    created_at: now,
  },
  created_at: now,
}
const timelineReplyPost = {
  id: timelineReplyId,
  profile: timelineProfileSummary,
  body: 'Direct reply to the selected timeline post.',
  links: [],
  media: [],
  reply_to: {
    id: timelinePostId,
    profile: timelineProfileSummary,
    body: timelinePost.body,
    created_at: now,
  },
  created_at: now,
}
const timelineResponses = {
  '/timeline/api/profiles': { profiles: [timelineProfile] },
  '/timeline/api/profiles/alpha': timelineProfile,
  '/timeline/api/posts': { posts: [timelinePost], next_cursor: null },
  [`/timeline/api/posts/${timelinePostId}`]: {
    post: timelinePost,
    parent: timelineParentPost,
    replies: [timelineReplyPost],
    reply_count: 1,
  },
}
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
  { label: 'activity-detail-unlisted-loading', path: '/activity?id=247', hold: '/activity/api/events/247/detail',
    responses: { ...activity, '/activity/api/events': { events: [{ ...event, id: 248, title: 'Unrelated activity event' }], next: null } },
    viewports: [{ width: 1440, height: 900 }, { width: 390, height: 844 }],
    sentinel: '.detail-panel [role=status]', content: ['finding event…'], absentContent: ['loading details…'] },
  { label: 'activity-missing-parent', path: '/activity?id=247', responses: activityReply(404, 'GitHub object not found'), sentinel: '.detail-panel h3', content: ['pull request unavailable', 'open pull request on GitHub'] },
  { label: 'activity-upstream-error', path: '/activity?id=247', responses: activityReply(502, 'GitHub did not return this object'), sentinel: '.detail-panel [role=alert]', content: ['details are unavailable: github did not return this object.', 'retry'] },
  { label: 'activity-list', path: '/activity', responses: activity, sentinel: '.list-column .row', content: [title] },
  { label: 'home-services', path: '/', responses: home, sentinel: 'main.home .rows .row', content: [service.name] },
  { label: 'home-details', path: '/', responses: home, sentinel: 'main.home details > summary', setup: page => page.locator('main.home details > summary').press('Enter'), settled: 'main.home details[open] dd code' },
  { label: 'home-empty', path: '/', responses: { '/api/services': { ...home['/api/services'], services: [] } }, sentinel: 'main :text("no services yet")' },
  { label: 'home-error', path: '/', responses: { '/api/services': failed }, sentinel: 'main [role=alert]' },
  { label: 'agent-history', path: '/agent?history', responses: agent, sentinel: '[data-conversation]', content: [row.title, row.preview], wideShot: true },
  { label: 'agent-transcript', path: '/agent', responses: agent, sentinel: '.markdown table', content: [...cells, line], wideShot: true },
  { label: 'artifacts-root', path: '/artifacts', responses: artifactResponses, sentinel: 'main :text-is("Archive"):visible' },
  { label: 'artifacts-deep-finder', path: '/artifacts?folder=folder-4', responses: artifactResponses, sentinel: `main :text-is("${artifacts[0].name}"):visible`, content: [folders.at(-1).name], wideShot: true },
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
  { label: 'board-history', path: boardPath, responses: editor, sentinel: '.board-canvas .excalidraw', setup: async page => { await click('button', 'board actions')(page); await click('menuitem', 'history…')(page) }, settled: '[role=dialog] .board-history li', boardPresence: true },
  { label: 'board-loading', path: boardPath, responses: editor, hold: `${boardApi}/scene`, boardPresence: true, sentinel: '.board-loading' },
  { label: 'board-error', path: boardPath, responses: { [`${boardApi}/scene`]: failed }, boardPresence: true, sentinel: 'h1:text-is("board unavailable")' },
  { label: 'board-trashed', path: boardPath, responses: { [`${boardApi}/scene`]: { status: 410, json: { code: 'board_trashed', detail: 'board is in trash' } } }, boardPresence: true, sentinel: 'main :text("restore it from trash to keep working")' },
  { label: 'board-trash-error', path: '/board/trash', responses: { '/board/api/trash': failed }, sentinel: 'main [role=alert]' },
  { label: 'board-trash-empty', path: '/board/trash', responses: { '/board/api/trash': collection([]) }, sentinel: 'main :text("trash is empty")' },
  { label: 'board-index', path: '/board', responses: boards, sentinel: 'a[href="/board/' + board.id + '"]', content: [board.title] },
  { label: 'board-trash', path: '/board/trash', responses: boards, sentinel: '.board-trash-actions', content: [board.title] },
  { label: 'documents-list', path: '/documents', responses: documents, sentinel: '.list-column .row', content: [documentRow.display_name] },
  { label: 'documents-detail', path: `/documents?id=${documentRow.id}`, responses: documents, sentinel: '.detail-panel h2', setup: click('button', 'Details'), settled: '.detail-panel form' },
  { label: 'documents-setup', path: '/documents', responses: { '/documents/api/documents': { status: 503, json: { code: 'setup_required', detail: 'Vault setup is required.' } } }, sentinel: 'main [role=alert]' },
  { label: 'health-retired', path: '/health', responses: health, sentinel: 'main ul.machines li', setup: page => page.locator('main details > summary').press('Enter'), settled: 'main details[open] article h2:text("fixture retired")' },
  { label: 'health-empty', path: '/health', responses: { '/api/machines': { machines: [] } }, sentinel: 'main :text("no reports yet")' },
  { label: 'health-error', path: '/health', responses: { '/api/machines': failed }, sentinel: 'main [role=alert]' },
  { label: 'health-machines', path: '/health', responses: health, sentinel: 'main ul.machines li', wideShot: true },
  { label: 'mcp-gateway', path: '/mcp', responses: mcpResponses, sentinel: 'main .mcp-calls:visible', wideShot: true },
  { label: 'mcp-read-only', path: '/mcp', responses: Object.fromEntries(['servers', 'clients', 'calls'].map(name => [`/mcp/api/admin/${name}`, { status: 403, json: { code: 'forbidden' } }])), sentinel: 'main :text("managing the gateway needs the admin login")' },
  { label: 'media-review', path: '/media', responses: mediaResponses, sentinel: 'main li button[aria-expanded]', wideShot: true,
    content: ['Jellyfin', 'into incoming on the media drive; each file imports after it stops changing.', 'Needs a year · 2 files · 4.2 GiB', 'Waiting to import · 1 file · 4.2 GiB', 'Importing · 2 files',
      'Planned folder Movies/Night Train (1998)', 'night.train.1998.en.srt', 'Imported just now · 2 files', ...mediaRowProblems, `Library folder ${archiveFolder}`, archiveSubtitle],
    chips: 'main li ul[aria-label="Files"] span.border',
    absentContent: ['Media details'] },
  { label: 'media-problems', path: '/media', sentinel: 'main [role=alert]',
    responses: { ...mediaResponses, '/media/api/status': { root: { readiness: 'ready', reason: null }, capacity: { state: 'blocked', free_bytes: 100 * 2 ** 30, reserve_bytes: 200 * 2 ** 30 }, jellyfin: { state: 'unreachable', web_url_state: 'missing' } } },
    content: ['The media drive has 100 GiB free, below the 200 GiB it keeps free, so imports and uploads are paused.', "Jellyfin isn't reachable, so library refreshes wait until it is back.", 'Jellyfin links are off: its web address is not set.'] },
  { label: 'media-review-detail', path: `/media?id=${mediaCandidateId}`, responses: mediaResponses, sentinel: 'main form button[type="submit"]' },
  { label: 'media-file-chips', path: `/media?id=${mediaCandidateId}`, responses: { ...mediaResponses, [`/media/api/candidates/${mediaCandidateId}`]: mediaChipDetail }, sentinel: 'main form button[type="submit"]', chips: '.media-detail li span.border',
    viewports: [{ width: 320, height: 700, mobile: true }, { width: 390, height: 844 }, { width: 768, height: 1024 }, { width: 1440, height: 900 }] },
  { label: 'media-empty', path: '/media', responses: { '/media/api/status': mediaReady, '/media/api/library': { review: { items: [], next_after: null }, library: { items: [], next_after: null }, jellyfin_home_url: null } }, sentinel: 'main :text("No media yet")', absentContent: ['media drive is', 'Jellyfin'] },
  { label: 'media-error', path: '/media', responses: { '/media/api/status': mediaReady, '/media/api/library': failed }, sentinel: 'main [role=alert]' },
  { label: 'pages-library-series-continue', path: '/pages', responses: pages, sentinel: `a[href="/pages/${publication.id}"]`, content: [seriesPart.title] },
  { label: 'pages-search', path: '/pages?q=Snapshot', responses: pages, sentinel: `a[href="/pages/${publication.id}"]`, content: [seriesPart.title] },
  { label: 'pages-filters', path: '/pages', responses: pages, sentinel: 'main button[aria-expanded]:visible', setup: page => page.getByRole('button', { name: 'filters', exact: true }).press('Enter'), settled: 'input[aria-label="search pages"]' },
  { label: 'pages-empty', path: '/pages', responses: { ...pages, '/artifacts/api/pages': [] }, sentinel: 'main :text("no published pages yet")' },
  { label: 'pages-error', path: '/pages', responses: { ...pages, '/artifacts/api/pages': failed }, sentinel: 'main [role=alert]' },
  { label: 'reader-loading', path: `/pages/${publication.id}`, responses: pages, hold: '/artifacts/api/pages', sentinel: '.page-reader[aria-busy]' },
  { label: 'reader-error', path: '/pages/missing', responses: { ...pages, '/artifacts/api/pages': failed }, sentinel: 'main :text("could not load this page")' },
  { label: 'reader-notes', path: `/pages/${publication.id}`, responses: pages, sentinel: '.page-reader iframe', setup: page => page.locator('.page-reader-notes').press('Enter'), settled: '.page-note', content: ['note line 13', ...anchorLabels], targets: ['.page-notes-compose [aria-pressed]'], wrappedTargets: true },
  { label: 'reader-notes-zoom-150', path: `/pages/${publication.id}`, responses: zoomPages, sentinel: '.page-reader iframe', setup: page => page.locator('.page-reader-notes').press('Enter'), settled: '.page-note', viewports: [{ width: 260, height: 563, deviceScaleFactor: 3, mobile: true }], content: ['Verify section heading spacing', 'notes.longsurname@example.org'], targets: ['.page-notes-compose [aria-pressed]', '.page-notes-compose button[type="submit"]', '.page-notes-sheet > .actions button'] },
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
  { label: 'accounts', path: '/accounts', sentinel: 'main button:text-is("disconnect")', responses: { '/accounts/api/connections': {
    key: 'ok', setup: [{ provider: 'linear', command: 'bin/nm accounts-import linear', revoke: 'Linear settings' }],
    connections: [{ id: 'con_0123456789abcdef', provider: 'linear', account: 'route-width-workspace-with-a-long-name', account_id: 'org-1',
      identity: { user: 'Sam Example', workspace: 'Route Width', admin: true }, status: 'connected',
      scopes: Array.from({ length: 43 }, (_, index) => `users.profile:read-scope-${index}`), expires_at: '2099-12-01T10:00:00Z',
      created_at: '2026-12-01T10:00:00Z', updated_at: '2026-12-01T10:00:00Z', last_used_at: '2026-12-01T10:00:00Z',
      clients: [{ client: 'activity', last_used_at: '2026-12-01T10:00:00Z' }] },
    { id: 'con_fedcba9876543210', provider: 'google', account: 'route.width.account.with.a.long.name@example.com', account_id: 'g-1',
      identity: { email: 'route.width.account.with.a.long.name@example.com' }, status: 'missing_scopes', missing_scopes: ['https://www.googleapis.com/auth/calendar'],
      scopes: ['https://mail.google.com/', 'https://www.googleapis.com/auth/gmail.settings.basic', 'openid', 'email'], expires_at: '2099-12-01T10:00:00Z',
      created_at: '2026-12-01T10:00:00Z', updated_at: '2026-12-01T10:00:00Z', last_used_at: null, clients: [],
      push: { state: 'failed', error: 'push_not_supported_for_this_calendar', calendars: 12, poll_only: [], renew_at: null } }],
  } } },
  { label: 'timeline-feed', path: '/timeline', responses: timelineResponses, sentinel: 'main h1:text-is("timeline")' },
  { label: 'timeline-profile', path: '/timeline/profile/alpha', responses: timelineResponses, sentinel: 'main h1:text-is("Alpha Agent")' },
  { label: 'timeline-post', path: `/timeline/post/${timelinePostId}`, responses: timelineResponses, sentinel: 'main h2:text-is("replies")' },
  // These routes mount before their held query resolves. The router fallback is only transient.
  { label: 'home-pending', path: '/', hold: '/api/services', responses: home,
    sentinel: 'main.home [role=status]:text-is("loading home…")',
    setup: async page => {
      const dashboard = page.locator('main.home')
      const checking = dashboard.getByRole('button', { name: 'Checking…', exact: true })
      assert.ok(await checking.isVisible() && await checking.isDisabled(), 'Home keeps the busy check button visible and disabled')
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
const representatives = ['home-services', 'accounts', 'activity-list', 'agent-transcript', 'artifacts-root', 'board-index',
  'documents-list', 'health-machines', 'mcp-gateway', 'media-review', 'pages-library-series-continue', 'relay-conversations', 'tasks-tickets',
  'timeline-feed', 'timeline-profile', 'timeline-post', 'artifact-text', 'board-trash', 'board-editor', 'pages-reader', 'not-found', 'board-history']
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
    for (const text of fixture.absentContent ?? []) {
      if (document.body.innerText.includes(text)) findings.push({ assertion: 'forbidden fixture text must be absent', text })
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
    if (fixture.chips) {
      const chips = [...document.querySelectorAll(fixture.chips)]
      if (!chips.length) findings.push({ assertion: 'fixture chips are visible', selector: fixture.chips })
      for (const chip of chips) if (lines(chip).length !== 1) findings.push({ assertion: 'a chip keeps its text on one line', ...evidence(chip), lines: lines(chip).length })
    }
    for (const selector of fixture.targets ?? []) {
      const targets = elements.filter(el => el.matches(selector))
      if (!targets.length) findings.push({ assertion: 'fixture targets are visible', selector })
      for (const el of targets) {
        const box = el.getBoundingClientRect()
        const textLines = lines(el)
        const minimum = viewport.width <= 390 ? 44 : 40
        if (box.width < minimum || box.height < minimum || textLines.some(line =>
          line.top < box.top - 1 || line.bottom > box.bottom + 1 || line.left < box.left - 1 || line.right > box.right + 1) ||
          fixture.wrappedTargets && viewport.width === 390 && textLines.length < 2) {
          findings.push({ assertion: 'full label fits its normal hit target', ...evidence(el), width: box.width, height: box.height })
        }
      }
    }
    if (fixture.label === 'reader-notes-zoom-150') {
      const sheet = document.querySelector('.page-notes-sheet')
      const body = sheet?.querySelector('.page-notes-body')
      const ol = body?.querySelector('ol')
      const field = sheet?.querySelector('#page-note-text')
      const close = sheet?.querySelector(':scope > .actions button')
      const filter = sheet?.querySelector('.segmented')
      if (!sheet || !body || !ol || !field || !close || !filter) {
        findings.push({ assertion: 'zoomed notes sheet renders sheet, body, list, composer, filter, and close button' })
      } else {
        const sBox = sheet.getBoundingClientRect()
        const fBox = field.getBoundingClientRect()
        const cBox = close.getBoundingClientRect()
        if (sBox.top < 11.5) findings.push({ assertion: 'zoomed notes sheet keeps top safe-area margin', top: sBox.top })
        if (Math.abs(sBox.bottom - viewport.height) > 1.5) findings.push({ assertion: 'zoomed notes sheet anchors to bottom', bottom: sBox.bottom, height: viewport.height })
        if (sBox.height < viewport.height - 20) findings.push({ assertion: 'zoomed notes sheet uses available viewport height', sheetHeight: +sBox.height.toFixed(1), viewportHeight: viewport.height })
        if (body.clientHeight < 400) findings.push({ assertion: 'zoomed notes body exposes usable scroll height', bodyClientHeight: body.clientHeight })
        if (sheet.scrollHeight > sheet.clientHeight + 1) findings.push({ assertion: 'outer notes sheet must not steal vertical scroll', sheetScrollHeight: sheet.scrollHeight, sheetClientHeight: sheet.clientHeight })
        if (body.scrollHeight <= body.clientHeight) findings.push({ assertion: 'notes body owns vertical scroll', bodyScrollHeight: body.scrollHeight, bodyClientHeight: body.clientHeight })
        if (parseFloat(getComputedStyle(field).fontSize) < 16) findings.push({ assertion: 'composer textarea stays at least 16px', fontSize: getComputedStyle(field).fontSize })
        if (fBox.height < 44 || cBox.height < 44 || cBox.bottom > sBox.bottom + 1) findings.push({ assertion: 'composer and close button stay visible at 44px+', fieldHeight: fBox.height, closeHeight: cBox.height })
        const prevScroll = body.scrollTop
        body.scrollTop = ol.offsetTop - body.offsetTop
        const bBox = body.getBoundingClientRect()
        const measureRows = () => [...ol.querySelectorAll('.page-note')].map(row => {
          const r = row.getBoundingClientRect()
          const vis = Math.max(0, Math.min(r.bottom, bBox.bottom) - Math.max(r.top, bBox.top))
          return { height: +r.height.toFixed(1), visible: +vis.toFixed(1), frac: r.height > 0 ? +(vis / r.height).toFixed(2) : 0 }
        })
        const atListTop = measureRows()
        const fullOrdinary = atListTop.filter(row => row.frac >= 0.99).length
        if (fullOrdinary < 2) findings.push({ assertion: 'at least two ordinary note rows fit after scrolling to the list', bodyClientHeight: body.clientHeight, atListTop })
        const longRow = ol.querySelectorAll('.page-note')[2]
        if (longRow) {
          body.scrollTop = longRow.offsetTop - body.offsetTop
          const atLong = measureRows()
          const longVis = atLong[2]
          const nextVis = atLong[3]
          if (!longVis || longVis.frac < 0.99 || !nextVis || nextVis.frac < 0.5) {
            findings.push({ assertion: 'long-author note plus materially more of the next row fit after scroll', bodyClientHeight: body.clientHeight, longVis, nextVis })
          }
        }
        body.scrollTop = prevScroll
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
  }, { fixture: { label: fixture.label, content: fixture.content, absentContent: fixture.absentContent, split: fixture.split, arcRow: fixture.arcRow, targets: fixture.targets, wrappedTargets: fixture.wrappedTargets, chips: fixture.chips }, viewport })
  // Playwright cannot send wheel input to mobile WebKit. The DOM and scrollLeft checks above still run.
  if (engine !== 'webkit' || !(viewport.mobile ?? viewport.width === 390)) {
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

const kitScrollerIds = ['kit-table-wide', 'kit-table-narrow', 'kit-scroll-wide', 'kit-pre-nowrap']

function readKitScrollCue(frame, forced = false) {
  return frame.evaluate(async ({ ids, forced }) => {
    const settle = () => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
    const scrollers = ids.map(id => document.getElementById(id))
    for (const el of scrollers) el.scrollLeft = 0
    await settle()
    const root = document.documentElement
    const documentWidth = { clientWidth: root.clientWidth, scrollWidth: root.scrollWidth }
    const [wide, narrow] = scrollers
    const caption = wide.querySelector('caption').getBoundingClientRect()
    const table = {
      display: getComputedStyle(wide).display,
      containerType: getComputedStyle(wide).containerType,
      captionWidth: caption.width,
      captionHeight: caption.height,
      captionBottom: caption.bottom,
      headTop: wide.querySelector('thead').getBoundingClientRect().top,
      fittingHeadWidth: narrow.querySelector('thead').getBoundingClientRect().width,
    }
    const samples = []
    for (const el of scrollers) {
      const style = getComputedStyle(el)
      const sample = {
        id: el.id, clientWidth: el.clientWidth, scrollWidth: el.scrollWidth,
        mask: style.maskImage,
        overflowX: style.overflowX, scrollbarWidth: style.scrollbarWidth, scrollbarColor: style.scrollbarColor,
      }
      if (forced) {
        const scrollbar = getComputedStyle(el, '::-webkit-scrollbar')
        sample.scrollbar = { width: scrollbar.width, height: scrollbar.height, display: scrollbar.display }
        sample.border = `${style.borderWidth} ${style.borderStyle}`
      } else if (el.scrollWidth > el.clientWidth) {
        el.scrollLeft = el.scrollWidth
        await settle()
        sample.end = { left: el.scrollLeft, mask: style.maskImage, clientWidth: el.clientWidth }
        el.scrollLeft = 0
        await settle()
        sample.returnMask = style.maskImage
      }
      samples.push(sample)
    }
    return { documentWidth, table, samples }
  }, { ids: kitScrollerIds, forced })
}

async function inspectKitScrollCue(page, viewport, engine, findings) {
  const handle = await page.locator('.page-reader iframe').elementHandle()
  const frame = await handle?.contentFrame()
  if (!frame) {
    findings.push({ assertion: 'pages-reader iframe must load kit document' })
    return
  }
  const wideTable = frame.locator('#kit-table-wide')
  await wideTable.waitFor({ timeout: 3500 })
  await frame.evaluate(() => document.fonts.ready.then(() => {}))
  const normal = await readKitScrollCue(frame)
  const mobile = viewport.width === 390
  const hasCue = mask => /gradient\(/i.test(mask)
  const checkLayout = ({ documentWidth, table, samples }, mode) => {
    if (documentWidth.scrollWidth > documentWidth.clientWidth) {
      findings.push({ assertion: 'kit document must not overflow horizontally', mode, ...documentWidth })
    }
    if (table.display !== 'block' || table.containerType !== 'inline-size' ||
        table.captionWidth <= 0 || table.captionHeight <= 0 || table.captionBottom > table.headTop + 1 ||
        table.fittingHeadWidth < samples[1].clientWidth - 2) {
      findings.push({ assertion: 'table.text must preserve container width and caption layout', mode, ...table })
    }
    for (const { id, clientWidth, scrollWidth } of samples) {
      const overflows = scrollWidth > clientWidth
      if ((id === 'kit-table-narrow' && overflows) || (mobile && id !== 'kit-table-narrow' && !overflows)) {
        findings.push({ assertion: 'unexpected kit scroller geometry', mode, id, clientWidth, scrollWidth })
      }
    }
  }
  checkLayout(normal, 'normal')
  for (const { id, clientWidth, scrollWidth, scrollbarWidth, overflowX, mask, end, returnMask } of normal.samples) {
    const overflows = scrollWidth > clientWidth
    if (scrollbarWidth === 'none' || overflowX !== 'auto') {
      findings.push({ assertion: 'kit scroller must not suppress scrollbars', id, scrollbarWidth, overflowX })
    }
    if (overflows ? !hasCue(mask) || !hasCue(returnMask) : mask !== 'none') {
      findings.push({ assertion: 'cue must appear at start and return only on overflowing scrollers', id, mask, returnMask, overflows })
    }
    if (end && (end.left <= 0 || end.mask !== 'none' || end.clientWidth !== clientWidth)) {
      findings.push({ assertion: 'cue must clear at scroll end without changing clientWidth', id, end, clientWidth })
    }
  }
  if (!mobile) return

  // Tab away and back to land on the wide table in keyboard modality.
  await wideTable.press('Tab')
  await page.keyboard.press('Shift+Tab')
  // WebKit on macOS keeps focus visible but does not natively scroll this fixture with ArrowRight on base either.
  if (engine === 'chromium') {
    const before = await wideTable.evaluate(el => el.scrollLeft)
    await page.keyboard.press('ArrowRight')
    try {
      await frame.waitForFunction(left => document.getElementById('kit-table-wide').scrollLeft > left, before, { timeout: 1000 })
    } catch (error) {
      if (error.name !== 'TimeoutError') throw error
      findings.push({ assertion: 'table.text must scroll natively with ArrowRight in chromium', before })
    }
  }
  const keyboard = await wideTable.evaluate(el => {
    const { outlineStyle, outlineWidth } = getComputedStyle(el)
    return { focusVisible: el.matches(':focus-visible'), outlineStyle, outlineWidth }
  })
  if (!keyboard.focusVisible || keyboard.outlineStyle === 'none' || parseFloat(keyboard.outlineWidth) < 2) {
    findings.push({ assertion: 'table.text must keep visible keyboard focus', ...keyboard })
  }

  await page.emulateMedia({ forcedColors: 'active' })
  try {
    if (!await frame.evaluate(() => matchMedia('(forced-colors: active)').matches)) {
      if (engine === 'chromium') findings.push({ assertion: 'chromium must activate forced-colors emulation' })
      return
    }
    const forced = await readKitScrollCue(frame, true)
    // The switch to native scrollbars can change clientWidth; check overflow within this mode.
    checkLayout(forced, 'forced')
    for (const sample of forced.samples) {
      const expectedBorder = sample.id === 'kit-pre-nowrap' ? '1px solid' : '0px none'
      if (sample.mask !== 'none' || sample.border !== expectedBorder || sample.overflowX !== 'auto' ||
          sample.scrollbarWidth !== 'auto' || sample.scrollbarColor !== 'auto' ||
          sample.scrollbar.width !== 'auto' || sample.scrollbar.height !== 'auto' || sample.scrollbar.display === 'none') {
        findings.push({ assertion: 'forced colors must keep native scrollbars without a custom cue', ...sample })
      }
    }
  } finally {
    await page.emulateMedia({ forcedColors: 'none' })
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
export async function assertRouteWidths(browser, engine, base, shard) {
  const failures = []
  const directory = process.env.SWEEP_WIDTH_SCREENSHOTS
  if (directory) await mkdir(directory, { recursive: true })
  let cases = 0
  const prefix = process.env.SWEEP_WIDTH_PREFIX
  assert.ok(fixtures.some(fixture => !prefix || fixture.label.startsWith(prefix)), 'width fixture selection must not be empty')
  let index = 0
  for (const fixture of fixtures) for (const viewport of fixture.viewports ?? viewports) for (const colorScheme of ['light', 'dark']) {
    const inShard = shard.includes(index++)
    if (!inShard || (prefix && !fixture.label.startsWith(prefix))) continue
    const label = `${engine} ${viewport.width}x${viewport.height} ${colorScheme} ${fixture.label} ${fixture.path}`
    const mobile = viewport.mobile ?? viewport.width === 390
    const context = await browser.newContext({ viewport: { width: viewport.width, height: viewport.height }, deviceScaleFactor: viewport.deviceScaleFactor ?? 1, colorScheme, hasTouch: mobile, isMobile: mobile, serviceWorkers: 'block', reducedMotion: 'reduce' })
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
      if (fixture.label === 'reader-notes-zoom-150') {
        const shortcut = await page.evaluate(() => /Mac|iPhone|iPad/.test(navigator.platform) ? 'Meta+k' : 'Control+k')
        await page.keyboard.press(shortcut)
        const paletteOpen = await page.locator('.dialog.palette').count()
        const focusInside = await page.evaluate(() => !!document.activeElement?.closest('.page-notes-sheet'))
        if (paletteOpen !== 0 || !focusInside) {
          failures.push(`${label}: modal Cmd-K block failed (paletteOpen=${paletteOpen}, focusInside=${focusInside})`)
        }
        await page.keyboard.press('Escape')
        await page.locator('.page-notes-sheet').waitFor({ state: 'detached', timeout: 3500 })
        const returned = await page.locator('button.page-reader-notes').evaluate(el => el === document.activeElement)
        if (!returned) failures.push(`${label}: Escape did not return focus to notes opener`)
      }
      cases++
    } catch (error) {
      const text = await page?.locator('main').first().innerText({ timeout: 250 }).catch(() => '')
      failures.push(`${label}: ${error.message}\nrendered: ${text?.slice(0, 350)}`)
    } finally {
      failures.push(...requests.map(request => `${label}: ${request}`))
      await context.close()
    }
  }
  assert.ok(!failures.length, `route width gate${shard.suffix} (${cases} rendered cases):\n${failures.join('\n')}`)
  console.log(`PASS ${engine} route width gate${shard.suffix}: ${cases} rendered cases`)
}

export { activity, agent, artifactResponses, board, boardApi, boardPath, boards, editor, folders, home, presence, tasks }
