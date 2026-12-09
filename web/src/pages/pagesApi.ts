import { readJson } from '../api'
import { mutate } from './artifactCommands'
import { api } from './artifactsApi'

export const pageKinds = ['video', 'lesson', 'explainer', 'interactive', 'report'] as const
export type PageKind = typeof pageKinds[number]
// Metadata fields come from the bundle's optional page.json; each is null (tags: empty) when the bundle has none.
export type PublishedPage = {
  id: string; title: string; url: string; updated_at: string; size: number; file_count: number
  // The current version's number: 1 at publish, one more for each replace and restore, never reused.
  version: number
  subtitle: string | null; kind: PageKind | null; tags: string[]; duration_sec: number | null; reading_time_min: number | null
  author: string | null; source_ticket: string | null; cover_url: string | null
  // Reading state: when the reader last opened the page, and when it was marked done. Replace keeps both.
  last_opened_at: string | null; done_at: string | null
  // Where the reader was in a kit page (nm-bridge): video times by element id, and the current section.
  progress: PageProgress | null
  // The page's place in a flat series: pages sharing a slug, ordered by position. Replace can move or drop it.
  series: PageSeries | null
}
export type PageSeries = { slug: string; title: string; position: number }
export type PageProgress = { media: Record<string, number>; section: string | null }
export type SourceKind = 'artifact' | 'folder'

function isPageUrl(value: unknown) {
  if (typeof value !== 'string') return false
  const url = URL.parse(value)
  return !!url && (url.protocol === 'https:' || url.protocol === 'http:') && !url.username && !url.password
}

const textOrNull = (value: unknown) => value === null || typeof value === 'string'
const countOrNull = (value: unknown) => value === null || Number.isInteger(value)

const isPage = (page: any): page is PublishedPage => typeof page?.id === 'string' && typeof page.title === 'string' &&
  isPageUrl(page.url) && typeof page.updated_at === 'string' && Number.isInteger(page.version) && typeof page.size === 'number' && typeof page.file_count === 'number' &&
  textOrNull(page.subtitle) && (page.kind === null || pageKinds.includes(page.kind)) &&
  Array.isArray(page.tags) && page.tags.every((tag: unknown) => typeof tag === 'string') &&
  countOrNull(page.duration_sec) && countOrNull(page.reading_time_min) && textOrNull(page.author) && textOrNull(page.source_ticket) &&
  textOrNull(page.last_opened_at) && textOrNull(page.done_at) && (page.progress === null || isProgress(page.progress)) &&
  (page.series === null || isSeries(page.series)) &&
  (page.cover_url === null || (typeof page.cover_url === 'string' && page.cover_url.startsWith(`${api}/pages/`)))

// The nm-bridge rules, the same as the server's: an id is a plain word, a time is 0 s to 24 h, at most 8 videos.
export const bridgeId = (value: unknown): value is string => typeof value === 'string' && /^[A-Za-z0-9_-]{1,64}$/.test(value)
export const bridgeTime = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 86_400
export const maxBridgeMedia = 8
export const plainObject = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && Object.getPrototypeOf(value) === Object.prototype
export const exactKeys = (value: object, keys: string[]) =>
  Object.keys(value).length === keys.length && keys.every(key => Object.hasOwn(value, key))

export const isProgress = (value: unknown): value is PageProgress => plainObject(value) && exactKeys(value, ['media', 'section']) &&
  plainObject(value.media) && Object.keys(value.media).length <= maxBridgeMedia &&
  Object.entries(value.media).every(([id, t]) => bridgeId(id) && bridgeTime(t)) && (value.section === null || bridgeId(value.section))

// "4:05", or "1:02:09" from an hour.
export function clock(seconds: number) {
  const [h, m, s] = [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, Math.floor(seconds % 60)]
  const pad = (n: number) => String(n).padStart(2, '0')
  return h ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`
}

const isSeries = (value: unknown): value is PageSeries => plainObject(value) && exactKeys(value, ['slug', 'title', 'position']) &&
  typeof value.slug === 'string' && typeof value.title === 'string' && Number.isInteger(value.position)

// One malformed row (a newer server field, a bad cover path) drops that row, not the whole library.
export const pageList = (body: unknown[]) => body.filter(isPage)

export async function listPages(signal: AbortSignal) {
  return pageList(await readJson<unknown[]>(await fetch(`${api}/pages`, { signal, cache: 'no-store' }), Array.isArray))
}

// A text search hit: where it matched (`at`, the caption group's start in seconds; null for any other text) and a plain
// text snippet, cut into parts, with `hit` on the matched words. Never HTML.
export type PageMatch = { at: number | null; snippet: { text: string; hit: boolean }[] }
export type PageHit = PublishedPage & { match: PageMatch }

const isMatch = (value: unknown): value is PageMatch => plainObject(value) && exactKeys(value, ['at', 'snippet']) &&
  (value.at === null || (typeof value.at === 'number' && Number.isFinite(value.at) && value.at >= 0)) &&
  Array.isArray(value.snippet) && value.snippet.every(part => plainObject(part) && exactKeys(part, ['text', 'hit']) &&
    typeof part.text === 'string' && typeof part.hit === 'boolean')

// The best text matches for q, best first.
export async function searchPages(q: string, signal: AbortSignal) {
  const body = await readJson<unknown[]>(await fetch(`${api}/pages?${new URLSearchParams({ q })}`, { signal, cache: 'no-store' }), Array.isArray)
  return body.filter((page: any): page is PageHit => isMatch(page?.match) && isPage(page))
}

export const pageLink = (id: string) => `/pages/${encodeURIComponent(id)}`

export type PageSource = FormData | { kind: SourceKind; id: string; title?: string }

export async function publishPage(source: PageSource, page?: PublishedPage): Promise<PublishedPage> {
  const path = page ? `/pages/${encodeURIComponent(page.id)}` : '/pages'
  const result = await (source instanceof FormData
    ? mutate(page ? 'PUT' : 'POST', path, source)
    : mutate(page ? 'PUT' : 'POST', `${path}/from-${source.kind}`, {
      [`${source.kind}_id`]: source.id, ...(!page && { title: source.title }),
    }))
  if (!isPage(result)) throw new Error('unexpected response')
  return result
}

export async function revokePage(page: PublishedPage) {
  if (await mutate('DELETE', `/pages/${encodeURIComponent(page.id)}`) !== null) throw new Error('revocation not confirmed.')
}

// One version in a page's history. The list never carries a token: a version opens only through its view redirect.
export type PageVersion = {
  version: number; current: boolean; note: string | null; published_by: string | null; created_at: string
  size: number; file_count: number; title: string; restored_from: number | null
}

const isVersion = (row: any): row is PageVersion => Number.isInteger(row?.version) && typeof row.current === 'boolean' &&
  textOrNull(row.note) && textOrNull(row.published_by) && typeof row.created_at === 'string' && typeof row.size === 'number' &&
  Number.isInteger(row.file_count) && typeof row.title === 'string' && countOrNull(row.restored_from)

const pagePath = (id: string) => `/pages/${encodeURIComponent(id)}`

// Newest first.
export async function listVersions(id: string, signal: AbortSignal) {
  return readJson<PageVersion[]>(await fetch(`${api}${pagePath(id)}/versions`, { signal, cache: 'no-store' }),
    body => Array.isArray(body) && body.every(isVersion))
}

// A frame source on the app origin; the server redirects it to the version's snapshot on the pages origin.
export const versionViewUrl = (id: string, version: number) => `${api}${pagePath(id)}/versions/${version}/view`

// `ifCurrent`: the version the caller saw as current; the server refuses (409) when the page changed since.
export async function restoreVersion(page: PublishedPage, version: number, ifCurrent: number): Promise<PublishedPage> {
  const result = await mutate('POST', `${pagePath(page.id)}/versions/${version}/restore`, { if_current: ifCurrent })
  if (!isPage(result) || result.id !== page.id) throw new Error('unexpected response')
  return result
}

export async function deleteVersion(id: string, version: number) {
  if (await mutate('DELETE', `${pagePath(id)}/versions/${version}`) !== null) throw new Error('deletion not confirmed.')
}

// One state change per request. It never changes updated_at, so the library order and the reader's frame stay.
export type PageStateChange = { opened: true } | { done: boolean } | { progress: PageProgress }

export async function setPageState(page: PublishedPage, change: PageStateChange): Promise<PublishedPage> {
  // keepalive: the last progress write is sent as the reader or the tab closes. The timeout: a hung write must not hold
  // back the writes queued behind it in the page-state scope.
  const result = await mutate('PATCH', `/pages/${encodeURIComponent(page.id)}`, change, { keepalive: true, signal: AbortSignal.timeout(15_000) })
  if (!isPage(result) || result.id !== page.id) throw new Error('unexpected response')
  return result
}

// A reader note on a page: plain text, written on a version, anchored to the section and video time the reader had
// (ids the page itself reported). Open until resolved, optionally in the version that fixed it.
export type PageNote = {
  id: number; page_id: string; version: number; section: string | null; media: string | null; at: number | null
  body: string; author: string | null; created_at: string; status: 'open' | 'resolved'
  resolved_at: string | null; resolved_by: string | null; resolved_version: number | null
}
// Where the reader was when the note was written: what `here()` of the bridge gives, each part optional.
export type NoteAnchor = { section: string | null; media: { id: string; t: number } | null }

export const isNote = (note: any): note is PageNote => Number.isInteger(note?.id) && typeof note.page_id === 'string' &&
  Number.isInteger(note.version) && (note.section === null || bridgeId(note.section)) &&
  (note.media === null ? note.at === null : bridgeId(note.media) && bridgeTime(note.at)) && typeof note.body === 'string' &&
  textOrNull(note.author) && typeof note.created_at === 'string' && (note.status === 'open' || note.status === 'resolved') &&
  textOrNull(note.resolved_at) && textOrNull(note.resolved_by) && countOrNull(note.resolved_version)

const notesPath = '/page-notes'
const isFeed = (body: any) => Array.isArray(body?.notes) && Number.isInteger(body.next_after) && typeof body.has_more === 'boolean'

// Every note on one page (at most 500, so at most 3 requests), newest first. A malformed row is dropped.
export async function listNotes(page: string, signal: AbortSignal) {
  const notes: PageNote[] = []
  for (let after = 0; ;) {
    const query = new URLSearchParams({ page, after: String(after), limit: '200' })
    const feed = await readJson<{ notes: unknown[]; next_after: number; has_more: boolean }>(
      await fetch(`${api}${notesPath}?${query}`, { signal, cache: 'no-store' }), isFeed)
    notes.push(...feed.notes.filter(isNote))
    if (!feed.has_more) return notes.reverse()
    after = feed.next_after
  }
}

async function noteResult(result: Promise<unknown>) {
  const note = await result
  if (!isNote(note)) throw new Error('unexpected response')
  return note
}

// Written on the page's current version (the server's default).
export const addNote = (page: string, body: string, anchor: NoteAnchor) => noteResult(mutate('POST', notesPath, {
  page_id: page, body, ...(anchor.section && { section: anchor.section }), ...(anchor.media && { media: anchor.media.id, at: anchor.media.t }),
}))

// `page`: a note id that is on another page is refused (409), never changed.
export const resolveNote = (note: PageNote, resolved: boolean) =>
  noteResult(mutate('PATCH', `${notesPath}/${note.id}`, { resolved, page: note.page_id }))

export async function deleteNote(note: PageNote) {
  if (await mutate('DELETE', `${notesPath}/${note.id}`) !== null) throw new Error('deletion not confirmed.')
}
