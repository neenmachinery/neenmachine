import { onlineManager, queryOptions, useMutation, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query'
import { isWriteRefusal, UnknownWrite } from '../api'
import { ArtifactRefusal } from './artifactCommands'
import { useArtifactsOnline } from './artifactsQuery'
import { listPages, publishPage, revokePage, type PageSource, type PublishedPage } from './pagesApi'

const pages = queryOptions({
  queryKey: ['pages'],
  queryFn: ({ signal }) => listPages(signal),
  staleTime: 15_000,
  gcTime: 10 * 60_000,
  retry: false,
  refetchOnWindowFocus: 'always',
  refetchOnReconnect: 'always',
})

export const pagesOffline = 'offline. reconnect to publish, replace, or revoke a page.'

export function usePages(search = '', enabled = true) {
  const query = useQuery({ ...pages, enabled })
  const online = useArtifactsOnline()
  const needle = search.trim().toLowerCase()
  const items = query.data?.filter(page => page.title.toLowerCase().includes(needle)) ?? []
  return { query, online, items }
}

// Navigation state between the library and the reader: the reader returns to the library entry it came from
// (with its search), and the library focuses the row of the page that was open.
// `entry`: that library entry's Navigation API key, so the reader goes back to it instead of adding a new entry.
export type ReaderState = { library: string; entry?: string }
export type LibraryState = { focus: string }

// Call on the library entry, just before opening the reader from it.
export const readerState = (library: string): ReaderState =>
  ({ library, entry: 'navigation' in window ? navigation.currentEntry?.key : undefined })

type Write = { source: PageSource; replace?: PublishedPage } | { revoke: PublishedPage }

async function refresh(client: QueryClient) {
  if (!onlineManager.isOnline()) return
  await client.cancelQueries(pages)
  await client.invalidateQueries({ queryKey: pages.queryKey, refetchType: 'none' })
  await client.fetchQuery(pages).catch(() => {})
}

export function pageWrites(client: QueryClient) {
  return {
    networkMode: 'always' as const,
    retry: false,
    mutationFn: async (write: Write) => {
      if (!onlineManager.isOnline() || !navigator.onLine) throw new Error(pagesOffline)
      let saved: PublishedPage | null
      try {
        if ('revoke' in write) {
          await revokePage(write.revoke)
          saved = null
        } else {
          saved = await publishPage(write.source, write.replace)
          if (write.replace && (saved.id !== write.replace.id || saved.url !== write.replace.url)) throw new Error('stable link not confirmed.')
        }
      } catch (error) {
        if (error instanceof ArtifactRefusal && isWriteRefusal(error.status)) {
          if (error.status === 409) await refresh(client)
          throw error
        }
        // A read can show current content, but cannot attribute a change to this request.
        await refresh(client)
        throw new UnknownWrite(error)
      }
      await client.cancelQueries(pages)
      const id = 'revoke' in write ? write.revoke.id : saved!.id
      client.setQueryData(pages.queryKey, current => current && [
        ...(saved ? [saved] : []), ...current.filter(page => page.id !== id),
      ])
      void client.invalidateQueries({ queryKey: pages.queryKey })
      return saved
    },
  }
}

export const usePageWrite = () => useMutation(pageWrites(useQueryClient()))
