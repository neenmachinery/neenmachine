import { onlineManager, replaceEqualDeep, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { UnknownWrite } from '../api'
import { denied, issueToken, readPage, revokeCredential, type Collections, type Collection, type NewToken, type Page } from './relayApi'
import { mergeMessages, type Threads } from './relayConversations'

const key = ['relay', 'admin'] as const
const onlineNow = () => onlineManager.isOnline() && navigator.onLine
const expired = (token: NewToken) => Date.parse(token.expires_at) <= Date.now()
type Snapshot = {
  threads: Threads
  messages: string | null
  joins: Page<Collections['joins']>
  machines: Page<Collections['machines']>
  'enrollment-tokens': Page<Collections['enrollment-tokens']>
  olderError?: Collection
}

async function refreshList<K extends Exclude<Collection, 'messages'>>(name: K, previous: Page<Collections[K]> | undefined, signal: AbortSignal) {
  const before = new Map(previous?.items.map(row => [row.id, row]))
  const items = new Map<string, Collections[K]>()
  let cursor = null
  do {
    const page: Page<Collections[K]> = await readPage(name, cursor, signal)
    for (const row of page.items) if (!items.has(row.id)) items.set(row.id, replaceEqualDeep(before.get(row.id), row))
    cursor = page.next_cursor
  } while (cursor && previous && (previous.next_cursor === null || BigInt(cursor) > BigInt(previous.next_cursor)))
  const rows = [...items.values()]
  const unchanged = previous?.items.length === rows.length && rows.every((row, index) => row === previous.items[index])
  return { items: unchanged ? previous.items : rows, next_cursor: cursor }
}

async function refreshMessages(loaded: Snapshot | undefined, signal: AbortSignal) {
  const head = await readPage('messages', null, signal)
  let cursor = head.next_cursor
  const items = head.items
  const index = loaded?.threads.index
  // The API has only backward cursors. Bridge a burst that pushed the previous head off page one.
  let overlap = items.some(row => index?.has(row.id))
  const now = Date.now()
  if (index && !overlap && [...index.values()].some(({ bubble }) => Date.parse(bubble.message.expires_at) > now)) {
    while (cursor && !overlap) {
      const page = await readPage('messages', cursor, signal)
      items.push(...page.items)
      overlap = page.items.some(row => index.has(row.id))
      cursor = page.next_cursor
    }
  }
  const tail = loaded?.messages
  const keepTail = overlap && cursor !== null && (tail === null || tail !== undefined && BigInt(tail) < BigInt(cursor))
  return { threads: mergeMessages(loaded?.threads, items, cursor === null, now), messages: keepTail ? tail! : cursor }
}

async function prepend(snapshot: Snapshot, name: Collection, signal: AbortSignal): Promise<Snapshot> {
  const cursor = name === 'messages' ? snapshot.messages : snapshot[name].next_cursor
  if (!cursor) return snapshot
  try {
    const next = await readPage(name, cursor, signal)
    if (name === 'messages') return { ...snapshot, threads: mergeMessages(snapshot.threads, next.items as Collections['messages'][], false), messages: next.next_cursor, olderError: undefined }
    const items = new Map(snapshot[name].items.map(row => [row.id, row]))
    for (const row of next.items) if (!items.has(row.id)) items.set(row.id, row)
    return { ...snapshot, [name]: { items: [...items.values()], next_cursor: next.next_cursor }, olderError: undefined }
  } catch (error) {
    if (denied(error) || signal.aborted) throw error
    return { ...snapshot, olderError: name }
  }
}

export const relayUnavailable = 'offline or relay unreachable. reconnect and refresh before changing access.'
type Shown = { token: NewToken; slug: string }

export function useRelay(scope: string) {
  const client = useQueryClient()
  const online = useSyncExternalStore(onlineManager.subscribe, onlineNow)
  const intent = useRef<Collection>(undefined)
  const writing = useRef(false)
  const [busy, setBusy] = useState(false)
  // The collection whose older page is loading: only its button shows the load, not the background refresh.
  const [loadingOlder, setLoadingOlder] = useState<Collection>()
  const [secret, setSecret] = useState<(Shown & { scope: string }) | null>(null)
  const [dismissal, setDismissal] = useState('')
  const query = useQuery({
    queryKey: key, structuralSharing: false, staleTime: 2000, refetchInterval: 4000, retry: false,
    queryFn: async ({ signal }): Promise<Snapshot | null> => {
      const previous = client.getQueryData<Snapshot | null>(key) ?? undefined
      const older = intent.current
      intent.current = undefined
      try {
        if (older && previous) return await prepend(previous, older, signal)
        const [messages, joins, machines, tokens] = await Promise.allSettled([
          refreshMessages(previous, signal), refreshList('joins', previous?.joins, signal),
          refreshList('machines', previous?.machines, signal), refreshList('enrollment-tokens', previous?.['enrollment-tokens'], signal),
        ])
        if ([messages, joins, machines, tokens].some(result => result.status === 'rejected' && denied(result.reason))) return null
        if (messages.status === 'rejected') throw messages.reason
        if (joins.status === 'rejected') throw joins.reason
        if (machines.status === 'rejected') throw machines.reason
        if (tokens.status === 'rejected') throw tokens.reason
        return { ...messages.value, joins: joins.value, machines: machines.value, 'enrollment-tokens': tokens.value, olderError: previous?.olderError }
      } catch (error) {
        if (denied(error)) return null
        throw error
      }
    },
  })
  const { data } = query
  const canWrite = online && !!data && !query.isError && !busy
  const shown = secret?.scope === scope && data?.['enrollment-tokens'].items.some(token => token.id === secret.token.id) && !expired(secret.token) ? secret : null
  useEffect(() => {
    if (!secret) return
    if (!shown) {
      setSecret(null)
      if (secret.scope === scope && data) setDismissal(expired(secret.token) ? 'token expired. create a new one if needed.' : 'token is no longer available.')
      return
    }
    const timer = setTimeout(() => {
      setSecret(null)
      setDismissal('token expired. create a new one if needed.')
    }, Date.parse(secret.token.expires_at) - Date.now())
    return () => clearTimeout(timer)
  }, [secret, shown, scope, data])
  useEffect(() => { setDismissal('') }, [scope])
  useEffect(() => {
    const hide = () => setSecret(null)
    window.addEventListener('pagehide', hide)
    return () => window.removeEventListener('pagehide', hide)
  }, [])
  const reveal = (token: NewToken, slug: string) => { setDismissal(''); setSecret({ token, slug, scope }) }
  const clear = () => { setDismissal(''); setSecret(null) }

  async function write<T>(action: () => Promise<T>, accept: (result: T, fresh: Snapshot) => void) {
    const current = client.getQueryState<Snapshot | null>(key)
    if (!onlineNow() || !current?.data || current.error || writing.current) throw new Error(relayUnavailable)
    writing.current = true
    setBusy(true)
    try {
      let result: T
      try {
        result = await action()
      } catch (error) {
        if (denied(error)) clear()
        await reconcile()
        throw error
      }
      const fresh = await reconcile()
      // The write went through, but its result is not confirmed: a retry could write twice (a second token).
      if (!fresh) throw new UnknownWrite(new Error('relay accepted the request, but current access could not be verified'))
      accept(result, fresh)
    } finally {
      writing.current = false
      setBusy(false)
    }
  }
  async function reconcile() {
    // Discard any read that began before the write settled, even when its response arrives later.
    await client.cancelQueries({ queryKey: key })
    await client.invalidateQueries({ queryKey: key, refetchType: 'none' })
    if (!onlineNow()) return null
    const result = await query.refetch()
    return !result.isError ? result.data : null
  }

  return {
    data, shown, dismissal, clear, online, canWrite, busy, failed: query.isError, pending: query.isPending, fetching: query.isFetching,
    retry: () => { void query.refetch({ cancelRefetch: false }) },
    loadingOlder,
    older(name: Collection) {
      if (!onlineNow() || writing.current || loadingOlder) return
      intent.current = name
      setLoadingOlder(name)
      // Replaces a background refresh in flight, so the press always loads.
      void query.refetch().finally(() => setLoadingOlder(undefined))
    },
    enroll: (slug: string, view: AbortSignal) => write(issueToken, (token, fresh) => {
      if (view.aborted) return
      if (expired(token) || !fresh['enrollment-tokens'].items.some(row => row.id === token.id)) throw new Error('token expired or is no longer available.')
      reveal(token, slug)
    }),
    revoke: (name: 'machines' | 'enrollment-tokens', id: string) => write(() => revokeCredential(name, id), (_, fresh) => {
      if (name === 'enrollment-tokens') {
        if (fresh[name].items.some(row => row.id === id)) throw new Error('token revocation is not yet reflected. refresh before retrying.')
        setSecret(previous => previous?.token.id === id ? null : previous)
      } else if (!fresh.machines.items.find(row => row.id === id)?.revoked_at) {
        throw new Error('machine revocation is not yet reflected. refresh before retrying.')
      }
    }),
  }
}
