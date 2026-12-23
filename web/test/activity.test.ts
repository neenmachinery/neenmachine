import { expect, test } from 'bun:test'
import { kindLabel } from '../src/activityKinds'
import { diffLines } from '../src/highlight'
import { listSkips, stepTo } from '../src/ListDetail'
import { applyChanges, selectRow } from '../src/urlParams'
import { isListedForCurrentQuery, kindUnder, mergeNewest, prTab, readFilters, seekMore, timeline, timelineProgress } from '../src/pages/activity'
import { isBoardContext, isPageContext } from '../src/pages/activityPageBoardDetail'
import { listStep } from '../src/ui'
import { replaceGlobals } from './globals'

test('notice imports without a document event listener', () => {
  // A fresh process isolates both the partial document and the notice module cache.
  const { exitCode, stderr } = Bun.spawnSync([process.execPath, '-e', `
    await import(${JSON.stringify(import.meta.resolve('sonner'))})
    const { replaceGlobals } = await import(${JSON.stringify(new URL('./globals.ts', import.meta.url).href)})
    replaceGlobals({ document: { querySelector: () => null } })
    await import(${JSON.stringify(new URL('../src/notice.tsx', import.meta.url).href)})
  `])
  expect({ exitCode, error: stderr.toString() }).toEqual({ exitCode: 0, error: '' })
})

const event = (id: number, minute: number) => ({
  id, source: 'github' as const, kind: 'push', title: `e${id}`, url: null, scope: null, actor: null,
  occurred_at: `2026-12-01T10:${String(minute).padStart(2, '0')}:00Z`,
})
const ids = (page: { events: { id: number }[] }) => page.events.map(({ id }) => id)

test('mergeNewest puts new rows in front and keeps the older loaded rows', () => {
  const loaded = { events: [event(5, 50), event(4, 40), event(3, 30), event(2, 20)], next: '2' }
  const fresh = { events: [event(6, 55), event(5, 50), event(4, 40)], next: '4' }
  expect(mergeNewest(fresh, loaded)).toEqual({ events: [...fresh.events, event(3, 30), event(2, 20)], next: '2' })
})

test('mergeNewest drops loaded rows it cannot connect to, and takes a complete fresh page as is', () => {
  const loaded = { events: [event(2, 20), event(1, 10)], next: '1' }
  // More new events than one page: the rows between are unknown, so the older ones go.
  expect(ids(mergeNewest({ events: [event(9, 59), event(8, 58)], next: '8' }, loaded))).toEqual([9, 8])
  expect(mergeNewest({ events: [event(3, 30), event(2, 20), event(1, 10)], next: null }, loaded).next).toBeNull()
})

test('the PR panel opens on description unless the URL says files, and a new row drops the tab', () => {
  expect(prTab(new URLSearchParams('id=7&tab=files'))).toBe('files')
  expect(prTab(new URLSearchParams('id=7'))).toBe('description')
  expect(prTab(new URLSearchParams('id=7&tab=nope'))).toBe('description')
  const open = new URLSearchParams('q=fix&id=7&tab=files')
  const select = (params: URLSearchParams, id: string | null) => applyChanges(params, selectRow(params, id)).toString()
  expect(select(open, '7')).toBe('q=fix&id=7&tab=files')
  expect(select(open, '8')).toBe('q=fix&id=8')
  expect(select(open, null)).toBe('q=fix')
  // A tab left in the URL with no panel open does not reach the next row.
  expect(select(new URLSearchParams('tab=files'), '8')).toBe('id=8')
})

const kinds = { github: ['pr_merged', 'comment'], linear: ['comment'], neenmachine: ['deploy'] }
const read = (search: string) => readFilters(new URLSearchParams(search), kinds, 'kind=pr_merged,comment,deploy')

test('changing source keeps a kind valid for it and resets another source kind to key activity', () => {
  expect(kindUnder('linear', 'github:comment')).toBe('key')
  expect(kindUnder('github', 'github:comment')).toBe('github:comment')
  expect(kindUnder('', 'linear:comment')).toBe('linear:comment')
  expect(kindUnder('neenmachine', 'all')).toBe('all')
  expect(kindUnder('neenmachine', 'key')).toBe('key')
})

test('filters read from the URL keep their param names and values', () => {
  expect(read('')).toEqual({ source: '', kind: 'key', q: '', query: 'kind=pr_merged%2Ccomment%2Cdeploy' })
  expect(read('source=linear&q=bug')).toEqual({ source: 'linear', kind: 'key', q: 'bug', query: 'kind=pr_merged%2Ccomment%2Cdeploy&source=linear&q=bug' })
  expect(read('source=github&kind=github:comment').query).toBe('source=github&kind=comment')
  expect(read('kind=linear:comment').query).toBe('source=linear&kind=comment')
  expect(read('kind=all&source=neenmachine').query).toBe('source=neenmachine')
  // Unknown values and a kind of another source read as the default.
  expect(read('source=gitlab&kind=github:nope')).toMatchObject({ source: '', kind: 'key' })
  expect(read('source=linear&kind=github:comment')).toMatchObject({ source: 'linear', kind: 'key' })
})

test('list keys move the active option and stop at the ends', () => {
  expect([listStep('ArrowDown', 0, 3), listStep('ArrowDown', 2, 3), listStep('ArrowUp', 0, 3)]).toEqual([1, 2, 0])
  expect([listStep('Home', 2, 3), listStep('End', 0, 3), listStep('a', 0, 3)]).toEqual([0, 2, null])
})

test('a patch cut after a newline does not end in an empty diff line', () => {
  expect(diffLines('@@ -1 +1 @@\n-a\n+b\n').map(({ text }) => text)).toEqual(['@@ -1 +1 @@', '-a', '+b'])
  expect(diffLines('@@ -1 +1 @@\r\n-a\r\n').map(({ text }) => text)).toEqual(['@@ -1 +1 @@\r', '-a'])
})

// A key event on a stand-in element inside the panel, whose ancestors match only the given selectors; the element itself matches none.
const keyOn = (key: string, ...within: string[]) => {
  const target = {
    closest: (list: string) => (list.split(', ').some((selector) => within.includes(selector)) ? target : null),
    matches: () => false,
  }
  return { key, target } as unknown as KeyboardEvent
}
const panel = { contains: () => true } as unknown as Element

test('list keys reach the list from the panel tabs and buttons, not from its media and scroll boxes', () => {
  // underModal reads the page; bun has none.
  let caret: object | null = null
  let modal: object | null = null
  const restore = replaceGlobals({ document: { querySelector: () => modal, getSelection: () => ({ focusNode: caret }) } })
  try {
    for (const key of ['j', 'k', 'ArrowDown', 'ArrowUp']) expect(listSkips(keyOn(key, '[role=tab]'), panel)).toBe(false)
    expect(listSkips(keyOn('Enter', '[role=tab]'), panel)).toBe(true)
    // A file link in the PR tabpanel, a json fold in a scroll region, a video, a drawn diagram: arrows stay theirs, j still moves the list.
    for (const box of ['[role=tabpanel]', '[role=region]', 'video', 'pre', '.mermaid']) {
      expect(listSkips(keyOn('ArrowDown', box), panel)).toBe(true)
      expect(listSkips(keyOn('j', box), panel)).toBe(false)
    }
    // The panel itself (focused on a phone, or after a click on its text) keeps no keys.
    const sheet = keyOn('Enter')
    expect(listSkips(sheet, sheet.target as Element)).toBe(false)
    // A click in a rendered code block (not focusable) focuses the panel itself, with the caret in the block: arrows stay there.
    const focused = { contains: () => true, closest: () => null, matches: () => false } as unknown as Element
    const clicked = { key: 'ArrowDown', target: focused }
    caret = { nodeType: 1, ...keyOn('ArrowDown', 'pre').target }
    expect(listSkips(clicked as unknown as KeyboardEvent, focused)).toBe(true)
    expect(listSkips({ ...clicked, key: 'j' } as unknown as KeyboardEvent, focused)).toBe(false)
    caret = { nodeType: 1, ...keyOn('ArrowDown').target }
    expect(listSkips(clicked as unknown as KeyboardEvent, focused)).toBe(false)
    caret = null
    expect(listSkips(keyOn('j', 'input'), null)).toBe(true)
    expect(listSkips(keyOn('j', '.choice-popup'), null)).toBe(true)
    // An open modal dialog (the image viewer) takes every key.
    modal = {}
    expect(listSkips(keyOn('j'), null)).toBe(true)
  } finally {
    restore()
  }
})

test('a list step starts from the open row, else from the focused row, else the first', () => {
  // Tab to row 0 (nothing open), then ↓: row 1, not row 0.
  expect([stepTo(-1, 0, 1, 5), stepTo(-1, 2, -1, 5), stepTo(-1, -1, 1, 5)]).toEqual([1, 1, 0])
  // An open row wins over focus elsewhere; the ends hold.
  expect([stepTo(3, 0, 1, 5), stepTo(4, -1, 1, 5), stepTo(0, -1, -1, 5)]).toEqual([4, 4, 0])
})

test('a linked event below the loaded rows loads older pages until it is found or cannot be', () => {
  const page: { events: ReturnType<typeof event>[]; next: string | null } = { events: [event(5, 50), event(4, 40)], next: '4' }
  const seek = { selected: '2' as string | null, page, pending: false, failed: false, at: undefined as string | undefined, pages: 0 }
  const cases: [string, Partial<typeof seek>, string | undefined][] = [
    ['no detail yet', {}, '4'],
    ['no link', { selected: null }, undefined],
    ['found', { selected: '4' }, undefined],
    ['no next cursor', { page: { ...page, next: null } }, undefined],
    ['pending', { pending: true }, undefined],
    ['failed', { failed: true }, undefined],
    ['9 pages', { pages: 9 }, '4'],
    ['10-page cap', { pages: 10 }, undefined],
    ['loaded rows older than the event', { at: event(2, 41).occurred_at }, undefined],
    ['equal timestamp', { at: event(2, 40).occurred_at }, '4'],
    ['event older than the loaded rows', { at: event(2, 20).occurred_at }, '4'],
  ]
  for (const [name, change, before] of cases) expect([name, seekMore({ ...seek, ...change })]).toEqual([name, before])
})

test('timeline keeps the last rows while a new query loads, and drops responses for an old query', () => {
  const a = { events: [event(2, 20), event(1, 10)], next: '1' }
  const b = { events: [event(3, 30)], next: null }
  let state = timeline({ query: 'a', shown: { query: 'a', page: a }, pending: null, failed: false }, { type: 'query', query: 'b' })
  // Loading b: a's rows stay shown, the cursor starts over.
  expect(state).toEqual({ query: 'b', shown: { query: 'a', page: a }, pending: {}, failed: false })
  state = timeline(state, { type: 'query', query: 'c' })
  // A late response for b must not replace the list for c.
  expect(timeline(state, { type: 'loaded', query: 'b', page: b })).toBe(state)
  expect(timeline(state, { type: 'failed', query: 'b' })).toBe(state)
  expect(timeline(state, { type: 'refreshed', query: 'c', page: b })).toBe(state)
  // c's first page replaces a's rows; it is not appended to them.
  state = timeline(state, { type: 'loaded', query: 'c', page: b })
  expect(state).toEqual({ query: 'c', shown: { query: 'c', page: b }, pending: null, failed: false })
  // A failed new query clears rows that belong to another query.
  expect(timeline(timeline(state, { type: 'query', query: 'd' }), { type: 'failed', query: 'd' }))
    .toEqual({ query: 'd', shown: undefined, pending: null, failed: true })
  // An older page for the current query is appended.
  expect(timeline({ ...state, pending: { before: '1' } }, { type: 'loaded', query: 'c', before: '1', page: a }).shown!.page.events.map(({ id }) => id)).toEqual([3, 2, 1])
})

test('timeline keeps a failed load failed while it retries, so the retry button stays until a load succeeds', () => {
  let state = timeline({ query: 'a', pending: null, failed: true }, { type: 'load', before: '5' })
  expect(state).toEqual({ query: 'a', pending: { before: '5' }, failed: true })
  state = timeline(state, { type: 'loaded', query: 'a', before: '5', page: { events: [], next: null } })
  expect(state.failed).toBe(false)
})

test('timelineProgress separates initial footer, keyed stale-row replacement, pagination, and current-query listing', () => {
  const aPage = { events: [event(2, 20), event(1, 10)], next: '1' }
  const bPage = { events: [event(3, 30)], next: null }

  // Initial load with no shown rows: immediate footer, no delayed filter cue, not listed.
  const initial = { query: 'a', shown: undefined, pending: {}, failed: false }
  expect(timelineProgress(initial)).toEqual({
    page: undefined, firstPagePending: true, queryReplacing: false, delayedQueryKey: null, showInitialFooter: true,
  })
  expect(isListedForCurrentQuery(initial, event(2, 20))).toBe(false)

  // Loaded current query: neither footer nor replacement cue; present item is listed.
  const loadedA = timeline(initial, { type: 'loaded', query: 'a', page: aPage })
  expect(timelineProgress(loadedA)).toEqual({
    page: aPage, firstPagePending: false, queryReplacing: false, delayedQueryKey: null, showInitialFooter: false,
  })
  expect(isListedForCurrentQuery(loadedA, event(2, 20))).toBe(true)
  expect(isListedForCurrentQuery(loadedA, undefined)).toBe(false)

  // Stale-row replacement: keyed by new query, no initial footer, stale rows never prove current listing.
  const replacingB = timeline(loadedA, { type: 'query', query: 'b' })
  expect(timelineProgress(replacingB)).toEqual({
    page: undefined, firstPagePending: true, queryReplacing: true, delayedQueryKey: 'b', showInitialFooter: false,
  })
  expect(isListedForCurrentQuery(replacingB, event(2, 20))).toBe(false)

  // Superseding replacement changes the delay key to the newest query.
  const replacingC = timeline(replacingB, { type: 'query', query: 'c' })
  expect(timelineProgress(replacingC).delayedQueryKey).toBe('c')

  // Failed replacement drops stale rows and hides both cue and initial footer.
  const failedC = timeline(replacingC, { type: 'failed', query: 'c' })
  expect(timelineProgress(failedC)).toEqual({
    page: undefined, firstPagePending: false, queryReplacing: false, delayedQueryKey: null, showInitialFooter: false,
  })

  // Failed query -> new filter shows immediate initial footer and no delayed cue.
  const recoverD = timeline(failedC, { type: 'query', query: 'd' })
  expect(timelineProgress(recoverD)).toEqual({
    page: undefined, firstPagePending: true, queryReplacing: false, delayedQueryKey: null, showInitialFooter: true,
  })

  // Retrying a failed query keeps failed=true so retry button owns progress, not the initial footer.
  const retryFailed = timeline(failedC, { type: 'load' })
  expect(timelineProgress(retryFailed)).toEqual({
    page: undefined, firstPagePending: true, queryReplacing: false, delayedQueryKey: null, showInitialFooter: false,
  })

  // Manual load-more / older-page seek does not trigger replacement cue or initial footer.
  const loadOlder = timeline(loadedA, { type: 'load', before: '1' })
  expect(timelineProgress(loadOlder)).toEqual({
    page: aPage, firstPagePending: false, queryReplacing: false, delayedQueryKey: null, showInitialFooter: false,
  })
  expect(isListedForCurrentQuery(loadOlder, event(2, 20))).toBe(true)

  // Minute refresh stays quiet.
  const refreshed = timeline(loadedA, { type: 'refreshed', query: 'a', page: bPage })
  expect(timelineProgress(refreshed).delayedQueryKey).toBeNull()
  expect(timelineProgress(refreshed).showInitialFooter).toBe(false)
})

test('activity kind labels include the documents reminder and failure kinds', () => {
  expect(kindLabel('document_failed')).toBe('document failed')
  expect(kindLabel('expiry_due')).toBe('document expiry due')
  expect(kindLabel('tax_packet_due')).toBe('tax packet due')
})

test('activity kind labels cover all nine page and board kinds', () => {
  expect([
    kindLabel('page_published'), kindLabel('page_updated'), kindLabel('page_restored'), kindLabel('page_noted'),
    kindLabel('board_created'), kindLabel('board_renamed'), kindLabel('board_updated'), kindLabel('board_trashed'), kindLabel('board_restored'),
  ]).toEqual([
    'page published', 'page updated', 'page restored', 'page note',
    'board created', 'board renamed', 'board updated', 'board trashed', 'board restored',
  ])
})

const hex32 = '0123456789abcdef0123456789abcdef'
const opHex32 = 'fedcba9876543210fedcba9876543210'
const iso = '2026-12-22T12:34:56.123456Z'

const samplePage = {
  id: hex32, title: 'release notes', subtitle: 'weekly summary', kind: 'report' as const,
  cover_url: `/artifacts/api/pages/${hex32}/cover`, tags: ['ops', 'weekly-2026'],
  duration_sec: 125, reading_time_min: 4, author: 'alice',
  series: { slug: 'weekly-notes', title: 'Weekly Notes', position: 2 },
  version: 3, updated_at: iso, url: `https://pages.example.test/p/${hex32}/`,
}

test('isPageContext validates live/revoked variants, exact kind/change pairs, Unicode bounds, and rejects malformed replies', () => {
  const pageEvent = (kind: string) => ({ source: 'neenmachine', kind })
  expect(isPageContext({ type: 'neenmachine_page_live', page: samplePage, change: { type: 'published', version: 1, object_title: 'release notes' } }, pageEvent('page_published'))).toBe(true)
  expect(isPageContext({ type: 'neenmachine_page_live', page: { ...samplePage, cover_url: null, subtitle: null, kind: null, tags: [], duration_sec: null, reading_time_min: null, author: null, series: null }, change: { type: 'updated', version: 2, object_title: 'release notes' } }, pageEvent('page_updated'))).toBe(true)
  expect(isPageContext({ type: 'neenmachine_page_live', page: samplePage, change: { type: 'restored', version: 3, restored_from: 1, object_title: 'release notes' } }, pageEvent('page_restored'))).toBe(true)
  // Worst valid 4000-scalar 4-byte Unicode note body + 200-scalar title stays under 20,480 canonical UTF-8 bytes.
  const maxBody = '😀'.repeat(4000)
  const maxTitle = '🚀'.repeat(200)
  expect(isPageContext({
    type: 'neenmachine_page_live', page: samplePage,
    change: { type: 'noted', version: 3, object_title: maxTitle, note_id: 9, body: maxBody, live: true, resolved: false },
  }, pageEvent('page_noted'))).toBe(true)
  expect(isPageContext({
    type: 'neenmachine_page_live', page: samplePage,
    change: { type: 'noted', version: 3, object_title: 'release notes', note_id: 9, body: 'line 1\n\tline 2', live: false, resolved: null },
  }, pageEvent('page_noted'))).toBe(true)
  expect(isPageContext({
    type: 'neenmachine_page_revoked', page: null,
    change: { type: 'noted', version: 3, object_title: 'release notes', note_id: 9, body: 'kept after revoke', live: false, resolved: null },
  }, pageEvent('page_noted'))).toBe(true)

  // Reject kind/change mismatch, revoked live note, live/resolved invariant violations, overlong cover_url, bad URLs, extra keys, and over-limit body.
  expect(isPageContext({ type: 'neenmachine_page_live', page: samplePage, change: { type: 'updated', version: 1, object_title: 'release notes' } }, pageEvent('page_published'))).toBe(false)
  expect(isPageContext({ type: 'neenmachine_page_revoked', page: null, change: { type: 'noted', version: 1, object_title: 'release notes', note_id: 1, body: 'x', live: true, resolved: false } }, pageEvent('page_noted'))).toBe(false)
  expect(isPageContext({ type: 'neenmachine_page_live', page: samplePage, change: { type: 'noted', version: 1, object_title: 'release notes', note_id: 1, body: 'x', live: true, resolved: null } }, pageEvent('page_noted'))).toBe(false)
  expect(isPageContext({ type: 'neenmachine_page_live', page: samplePage, change: { type: 'noted', version: 1, object_title: 'release notes', note_id: 1, body: 'x', live: false, resolved: true } }, pageEvent('page_noted'))).toBe(false)
  expect(isPageContext({ type: 'neenmachine_page_live', page: { ...samplePage, cover_url: `/${'a'.repeat(2048)}` }, change: { type: 'published', version: 1, object_title: 'release notes' } }, pageEvent('page_published'))).toBe(false)
  expect(isPageContext({ type: 'neenmachine_page_live', page: { ...samplePage, cover_url: 'javascript:alert(1)' }, change: { type: 'published', version: 1, object_title: 'release notes' } }, pageEvent('page_published'))).toBe(false)
  expect(isPageContext({ type: 'neenmachine_page_live', page: { ...samplePage, cover_url: '//evil.example/a.png' }, change: { type: 'published', version: 1, object_title: 'release notes' } }, pageEvent('page_published'))).toBe(false)
  expect(isPageContext({ type: 'neenmachine_page_live', page: { ...samplePage, url: 'https://pages.example.test/p/other/' }, change: { type: 'published', version: 1, object_title: 'release notes' } }, pageEvent('page_published'))).toBe(false)
  expect(isPageContext({ type: 'neenmachine_page_live', page: samplePage, change: { type: 'noted', version: 1, object_title: 'release notes', note_id: 1, body: '😀'.repeat(4001), live: true, resolved: false } }, pageEvent('page_noted'))).toBe(false)
  expect(isPageContext({ type: 'neenmachine_page_live', page: samplePage, change: { type: 'published', version: 1, object_title: 'release notes' }, author: { name: 'alice', login: null } }, pageEvent('page_published'))).toBe(false)
  expect(isPageContext({ type: 'neenmachine_page_revoked', page: samplePage, change: { type: 'published', version: 1, object_title: 'release notes' } }, pageEvent('page_published'))).toBe(false)
})

test('isBoardContext validates live/trashed/purged variants, exact URLs, revision rules, and UTF-8 bounds', () => {
  const boardEvent = (kind: string) => ({ source: 'neenmachine', kind })
  const liveBoard = {
    id: hex32, title: 'architecture', revision: 4, updated_at: iso,
    url: `/board/${hex32}`, render_url: `/board/api/boards/${hex32}/render.png?revision=4`,
  }
  const trashedBoard = {
    id: hex32, title: 'architecture', revision: 4, updated_at: iso,
    url: '/board/trash', render_url: null,
  }
  expect(isBoardContext({ type: 'neenmachine_board_live', board: liveBoard, change: { type: 'created', revision: 0, object_title: 'architecture' } }, boardEvent('board_created'))).toBe(true)
  expect(isBoardContext({ type: 'neenmachine_board_live', board: liveBoard, change: { type: 'renamed', revision: 2, object_title: 'architecture' } }, boardEvent('board_renamed'))).toBe(true)
  expect(isBoardContext({ type: 'neenmachine_board_live', board: liveBoard, change: { type: 'updated', revision: 4, operation_id: opHex32, object_title: 'architecture', change_summary: '😀'.repeat(500) } }, boardEvent('board_updated'))).toBe(true)
  expect(isBoardContext({ type: 'neenmachine_board_trashed', board: trashedBoard, change: { type: 'trashed', revision: 4, object_title: 'architecture' } }, boardEvent('board_trashed'))).toBe(true)
  expect(isBoardContext({ type: 'neenmachine_board_purged', board: null, change: { type: 'restored', revision: 4, object_title: 'architecture' } }, boardEvent('board_restored'))).toBe(true)

  // Reject wrong created revision, wrong URLs, trashed with render_url, kind mismatch, >2000-byte summary, and extra keys.
  expect(isBoardContext({ type: 'neenmachine_board_live', board: liveBoard, change: { type: 'created', revision: 1, object_title: 'architecture' } }, boardEvent('board_created'))).toBe(false)
  expect(isBoardContext({ type: 'neenmachine_board_live', board: { ...liveBoard, render_url: `/board/api/boards/${hex32}/render.png?revision=3` }, change: { type: 'renamed', revision: 4, object_title: 'architecture' } }, boardEvent('board_renamed'))).toBe(false)
  expect(isBoardContext({ type: 'neenmachine_board_trashed', board: { ...trashedBoard, url: `/board/${hex32}` }, change: { type: 'trashed', revision: 4, object_title: 'architecture' } }, boardEvent('board_trashed'))).toBe(false)
  expect(isBoardContext({ type: 'neenmachine_board_trashed', board: { ...trashedBoard, render_url: liveBoard.render_url }, change: { type: 'trashed', revision: 4, object_title: 'architecture' } }, boardEvent('board_trashed'))).toBe(false)
  expect(isBoardContext({ type: 'neenmachine_board_live', board: liveBoard, change: { type: 'updated', revision: 4, operation_id: opHex32, object_title: 'architecture', change_summary: '😀'.repeat(501) } }, boardEvent('board_updated'))).toBe(false)
  expect(isBoardContext({ type: 'neenmachine_board_live', board: liveBoard, change: { type: 'renamed', revision: 4, object_title: 'architecture' } }, boardEvent('board_updated'))).toBe(false)
  expect(isBoardContext({ type: 'neenmachine_board_purged', board: liveBoard, change: { type: 'trashed', revision: 4, object_title: 'architecture' } }, boardEvent('board_trashed'))).toBe(false)
  expect(isBoardContext({ type: 'neenmachine_board_purged', board: null, change: { type: 'trashed', revision: 4, object_title: 'architecture' }, extra: true }, boardEvent('board_trashed'))).toBe(false)
})
