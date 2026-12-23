import { useLocation } from 'react-router'
import { draftKey, readSessionDraft, updateSessionDraft, useDraftUnload, useSessionDraft } from '../sessionDraft'
import type { Comment } from './tasksApi'

export type SentState = 'sending' | 'checking' | 'retry'

// A sent comment stays in the outbox, next to the draft, until the server confirms or refuses it.
// `key` is the stable client-generated Idempotency-Key reused across reload and retry.
// `listed` holds comment ids known not to be this one, so display dedupe never hides a second identical send.
export type Sent = { id: number; key: string; page: string; body: string; listed: string[]; state: SentState; error: string }
type Stored = { values: { body: string }; outbox: Sent[]; restored: { id: number; body: string }[]; error: string }
const empty: Stored = { values: { body: '' }, outbox: [], restored: [], error: '' }
// Sends from an earlier page load have no live request left; they replay with their saved Idempotency-Key.
const page = Math.random().toString(36).slice(2)
let lastId = 0

function newIdempotencyKey() {
  const cryptoApi = globalThis.crypto
  if (cryptoApi?.getRandomValues) {
    const bytes = new Uint8Array(16)
    cryptoApi.getRandomValues(bytes)
    return Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('')
  }
  if (cryptoApi?.randomUUID) return cryptoApi.randomUUID().replaceAll('-', '')
  return `${Date.now().toString(16)}${Math.random().toString(16).slice(2)}`.padEnd(32, '0').slice(0, 32)
}

// A post cut off by leaving the page is settled by the next page load; explicit user actions reset a canceled prompt.
let leaving = false
window.addEventListener('beforeunload', () => { leaving = true })
window.addEventListener('pagehide', () => { leaving = true })
window.addEventListener('pageshow', () => { leaving = false })
export const pageLeaving = () => leaving

export const isOrphanSend = (item: Pick<Sent, 'page'>) => item.page !== page
export const sendStatus = (item: Pick<Sent, 'page' | 'state' | 'error'>) =>
  item.state === 'retry'
    ? item.error || 'could not confirm whether this comment was saved. check the connection and retry.'
    : item.state === 'checking' || item.page !== page
      ? 'checking whether this comment was saved…'
      : 'sending…'

const strings = (value: unknown): value is string[] => Array.isArray(value) && value.every(item => typeof item === 'string')
const validKey = (value: unknown): value is string => typeof value === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(value)
const validState = (value: unknown): value is SentState => value === 'sending' || value === 'checking' || value === 'retry'
const isSent = (value: Partial<Sent> | null): value is Sent =>
  typeof value?.id === 'number' && validKey(value.key) && typeof value.page === 'string' &&
  typeof value.body === 'string' && strings(value.listed) && validState(value.state) && typeof value.error === 'string'

const storageError = 'could not save this comment to browser storage before sending. your text was kept; free tab storage or allow session storage and try again.'

function read(key: string) {
  return readSessionDraft<Stored>(key, (input) => {
    const values = input.values as { body?: unknown } | undefined
    if (typeof values?.body !== 'string') return
    const list = (value: unknown) => Array.isArray(value) ? value : []
    return {
      values: { body: values.body },
      outbox: list(input.outbox).filter(isSent),
      restored: list(input.restored).filter((item): item is { id: number; body: string } => typeof item?.id === 'number' && typeof item.body === 'string'),
      error: typeof input.error === 'string' ? input.error : '',
    }
  })
}

// Each fetched comment confirms at most one pending display entry, oldest first.
function match(sent: Sent[], comments: Comment[]) {
  const used: string[] = []
  const missing = sent.filter((item) => {
    const found = comments.find(({ id, body }) => body === item.body && !item.listed.includes(id) && !used.includes(id))
    if (found) used.push(found.id)
    return !found
  })
  return { missing, used }
}
export const unconfirmed = (sent: Sent[], comments: Comment[]) => match(sent, comments).missing

// Refused bodies go back into the field in send order, ahead of anything typed since.
function restore(draft: Stored, failed: Sent[], error: string): Stored {
  const prefix = draft.restored.map(({ body }) => body).join('\n\n')
  const kept = draft.restored.length > 0 && draft.values.body.startsWith(prefix)
  const restored = [...(kept ? draft.restored : []), ...failed.map(({ id, body }) => ({ id, body }))].sort((a, b) => a.id - b.id)
  const typed = (kept ? draft.values.body.slice(prefix.length) : draft.values.body).trim()
  return {
    values: { body: [...restored.map(({ body }) => body), typed].filter(Boolean).join('\n\n') },
    outbox: draft.outbox.filter(({ id }) => !failed.some(item => item.id === id)),
    restored,
    error,
  }
}

function isPersisted(key: string, sent: Sent) {
  return read(key)?.outbox.some(
    item => item.id === sent.id && item.key === sent.key && item.body === sent.body && item.page === sent.page && item.state === sent.state,
  ) ?? false
}

export type SentHandle = {
  confirm: (commentId: string) => void
  fail: (error: string) => void
  checking: () => void
  unknown: () => void
  retryLater: (error: string) => void
}

export type SentDispatch = Pick<Sent, 'id' | 'key' | 'body'> & SentHandle

export function useCommentDraft(ticket: string) {
  const { pathname } = useLocation()
  const key = draftKey('task', pathname, `comment:${ticket}`)
  const slot = useSessionDraft(key, () => read(key))
  useDraftUnload(!!slot.record, slot.flush)
  const draft = slot.record ?? empty
  const update = (next: (draft: Stored) => Stored, flush = false) => {
    updateSessionDraft<Stored>(key, () => read(key), 'comment', (current) => {
      const value = next(current ?? empty)
      if (value === (current ?? empty)) return current
      // Nothing typed and nothing unconfirmed: no draft, so nothing guards a reload.
      return value.values.body || value.outbox.length ? value : undefined
    })
    if (flush) slot.flush()
  }
  const handle = (id: number): SentHandle => ({
    confirm: (commentId: string) => update((current) => ({
      ...current,
      outbox: current.outbox
        .filter(item => item.id !== id)
        .map(item => ({ ...item, listed: item.listed.includes(commentId) ? item.listed : [...item.listed, commentId] })),
    }), true),
    fail: (error: string) => update((current) => {
      const target = current.outbox.find(item => item.id === id)
      return target ? restore(current, [target], error) : current
    }, true),
    // Replaying on this page after an uncertain first reply: keep attached to this page in checking state.
    checking: () => update((current) => ({
      ...current,
      outbox: current.outbox.map(item => item.id === id ? { ...item, page, state: 'checking' as const, error: '' } : item),
    }), true),
    // Cut off by page unload: mark detached (`page: ''`) so reload or a canceled unload prompt replays it.
    unknown: () => update((current) => ({
      ...current,
      outbox: current.outbox.map(item => item.id === id ? { ...item, page: '', state: 'checking' as const, error: '' } : item),
    }), true),
    // Replay also could not reach the server: keep on this page in retry state (no loop) with the exact Idempotency-Key;
    // a manual retry or a page reload (new `page`) will replay it again.
    retryLater: (error: string) => update((current) => ({
      ...current,
      outbox: current.outbox.map(item => item.id === id ? { ...item, page, state: 'retry' as const, error } : item),
    }), true),
  })
  return {
    body: draft.values.body,
    outbox: draft.outbox,
    error: draft.error,
    dirty: !!slot.record,
    slotDirty: slot.dirty,
    change: (body: string) => { leaving = false; update((current) => ({ ...current, values: { body } })) },
    // Clear only editable draft text and refusal errors; in-flight/pending outbox sends keep their keys and tracking.
    discardText: () => { leaving = false; update((current) => ({ ...current, values: { body: '' }, restored: [], error: '' }), true) },
    // Move the field into the outbox with a stable Idempotency-Key proven readable from sessionStorage before dispatch.
    send(listed: string[]): SentDispatch | null {
      leaving = false
      let previous: Stored | undefined
      let sent: Sent | undefined
      update((current) => {
        previous = current
        sent = {
          id: lastId = Math.max(Date.now(), lastId + 1),
          key: newIdempotencyKey(),
          page,
          body: current.values.body,
          listed,
          state: 'sending',
          error: '',
        }
        return { values: { body: '' }, outbox: [...current.outbox, sent], restored: [], error: '' }
      }, true)
      if (!sent || !isPersisted(key, sent)) {
        const failed = sent
        update((current) => ({
          values: { body: previous?.values.body ?? failed?.body ?? '' },
          outbox: failed ? current.outbox.filter(item => item.id !== failed.id) : current.outbox,
          restored: previous?.restored ?? [],
          error: storageError,
        }), true)
        return null
      }
      return { id: sent.id, key: sent.key, body: sent.body, ...handle(sent.id) }
    },
    // Re-attach an orphan or retry entry to this page load to replay with its persisted Idempotency-Key.
    beginCheck(id: number): SentHandle {
      leaving = false
      update((current) => ({
        ...current,
        outbox: current.outbox.map(item => item.id === id ? { ...item, page, state: 'checking' as const, error: '' } : item),
      }), true)
      return handle(id)
    },
  }
}
