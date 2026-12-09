import { readJson } from '../api'
import { mutate } from './artifactCommands'
import { api } from './artifactsApi'

export const pageKinds = ['video', 'lesson', 'explainer', 'interactive', 'report'] as const
export type PageKind = typeof pageKinds[number]
// Metadata fields come from the bundle's optional page.json; each is null (tags: empty) when the bundle has none.
export type PublishedPage = {
  id: string; title: string; url: string; updated_at: string; size: number; file_count: number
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
  isPageUrl(page.url) && typeof page.updated_at === 'string' && typeof page.size === 'number' && typeof page.file_count === 'number' &&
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

// One state change per request. It never changes updated_at, so the library order and the reader's frame stay.
export type PageStateChange = { opened: true } | { done: boolean } | { progress: PageProgress }

export async function setPageState(page: PublishedPage, change: PageStateChange): Promise<PublishedPage> {
  // keepalive: the last progress write is sent as the reader or the tab closes. The timeout: a hung write must not hold
  // back the writes queued behind it in the page-state scope.
  const result = await mutate('PATCH', `/pages/${encodeURIComponent(page.id)}`, change, { keepalive: true, signal: AbortSignal.timeout(15_000) })
  if (!isPage(result) || result.id !== page.id) throw new Error('unexpected response')
  return result
}
