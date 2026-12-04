import { readJson } from '../api'
import { mutate } from './artifactCommands'
import { api } from './artifactsApi'

export type PublishedPage = { id: string; title: string; url: string; updated_at: string; size: number; file_count: number }
export type SourceKind = 'artifact' | 'folder'

function isPageUrl(value: unknown) {
  if (typeof value !== 'string') return false
  const url = URL.parse(value)
  return !!url && (url.protocol === 'https:' || url.protocol === 'http:') && !url.username && !url.password
}

const isPage = (page: any): page is PublishedPage => typeof page?.id === 'string' && typeof page.title === 'string' &&
  isPageUrl(page.url) && typeof page.updated_at === 'string' && typeof page.size === 'number' && typeof page.file_count === 'number'

export async function listPages(signal: AbortSignal) {
  return readJson<PublishedPage[]>(await fetch(`${api}/pages`, { signal, cache: 'no-store' }),
    (body) => Array.isArray(body) && body.every(isPage))
}

export const pageLink = (id: string) => `/pages?${new URLSearchParams({ id })}`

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
