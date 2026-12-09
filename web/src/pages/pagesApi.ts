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
}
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
  textOrNull(page.last_opened_at) && textOrNull(page.done_at) &&
  (page.cover_url === null || (typeof page.cover_url === 'string' && page.cover_url.startsWith(`${api}/pages/`)))

// One malformed row (a newer server field, a bad cover path) drops that row, not the whole library.
export const pageList = (body: unknown[]) => body.filter(isPage)

export async function listPages(signal: AbortSignal) {
  return pageList(await readJson<unknown[]>(await fetch(`${api}/pages`, { signal, cache: 'no-store' }), Array.isArray))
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
export type PageStateChange = { opened: true } | { done: boolean }

export async function setPageState(page: PublishedPage, change: PageStateChange): Promise<PublishedPage> {
  const result = await mutate('PATCH', `/pages/${encodeURIComponent(page.id)}`, change)
  if (!isPage(result) || result.id !== page.id) throw new Error('unexpected response')
  return result
}
