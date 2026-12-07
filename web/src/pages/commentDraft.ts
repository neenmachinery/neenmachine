import { useLocation } from 'react-router'
import { draftKey, readSessionDraft, updateSessionDraft, useDraftUnload, useSessionDraft } from '../sessionDraft'
import type { Comment } from './tasksApi'

// A sent comment stays in the outbox, next to the draft, until the server confirms it.
// `listed` holds comment ids known not to be this one, so a fetched comment can confirm it.
export type Sent = { id: number; page: string; body: string; listed: string[] }
type Stored = { values: { body: string }; outbox: Sent[]; restored: { id: number; body: string }[]; error: string }
const empty: Stored = { values: { body: '' }, outbox: [], restored: [], error: '' }
// Sends from an earlier page load have no live request left; they are reconciled against the comment list.
const page = Math.random().toString(36).slice(2)
let lastId = 0
// A post cut off by leaving the page is settled by the next page load; asking for the list while leaving only fails.
// shortcut: a canceled leave prompt keeps the flag, so a later unanswered post waits for the next list load; track the prompt if that shows up.
let leaving = false
window.addEventListener('beforeunload', () => { leaving = true })
window.addEventListener('pageshow', () => { leaving = false })
export const pageLeaving = () => leaving
const strings = (value: unknown): value is string[] => Array.isArray(value) && value.every(item => typeof item === 'string')
const isSent = (value: Partial<Sent> | null): value is Sent => typeof value?.id === 'number' && typeof value.page === 'string' && typeof value.body === 'string' && strings(value.listed)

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

// Each fetched comment confirms at most one sent comment, oldest first.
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

// Failed bodies go back into the field in send order, ahead of anything typed since.
function restore(draft: Stored, failed: Sent[], error: string): Stored {
  const prefix = draft.restored.map(({ body }) => body).join('\n\n')
  const kept = draft.restored.length > 0 && draft.values.body.startsWith(prefix)
  const restored = [...(kept ? draft.restored : []), ...failed.map(({ id, body }) => ({ id, body }))].sort((a, b) => a.id - b.id)
  const typed = (kept ? draft.values.body.slice(prefix.length) : draft.values.body).trim()
  return { values: { body: [...restored.map(({ body }) => body), typed].filter(Boolean).join('\n\n') },
    outbox: draft.outbox.filter(({ id }) => !failed.some(item => item.id === id)), restored, error }
}

export function useCommentDraft(ticket: string) {
  const { pathname } = useLocation()
  const key = draftKey('task', pathname, `comment:${ticket}`)
  const slot = useSessionDraft(key, () => read(key))
  useDraftUnload(!!slot.record, slot.flush)
  const draft = slot.record ?? empty
  const update = (next: (draft: Stored) => Stored) => updateSessionDraft<Stored>(key, () => read(key), 'comment', (current) => {
    const value = next(current ?? empty)
    if (value === (current ?? empty)) return current
    // Nothing typed and nothing unconfirmed: no draft, so nothing guards a reload.
    return value.values.body || value.outbox.length ? value : undefined
  })
  return {
    body: draft.values.body, outbox: draft.outbox, error: draft.error, dirty: !!slot.record,
    change: (body: string) => update((current) => ({ ...current, values: { body } })),
    // Move the field into the outbox; the result settles that one send even after the form closes.
    send(listed: string[]) {
      const sent: Sent = { id: lastId = Math.max(Date.now(), lastId + 1), page, body: draft.values.body, listed }
      update((current) => ({ values: { body: '' }, outbox: [...current.outbox, sent], restored: [], error: '' }))
      return {
        confirm: (comment: string) => update((current) => ({ ...current,
          outbox: current.outbox.filter(({ id }) => id !== sent.id).map(item => ({ ...item, listed: [...item.listed, comment] })) })),
        fail: (error: string) => update((current) => restore(current, [sent], error)),
        // No answer (network, page unload): the post may have been saved, so the comment list decides.
        unknown: (error: string) => update((current) => ({ ...current, error,
          outbox: current.outbox.map(item => item.id === sent.id ? { ...item, page: '' } : item) })),
      }
    },
    // Sends without a live request (an earlier page load, or no answer) are confirmed by the list or come back.
    // Pass only a server read: a list with local additions can lack a saved comment whose reply was lost.
    reconcile: (comments: Comment[]) => update((current) => {
      const orphans = current.outbox.filter(item => item.page !== page)
      if (!orphans.length) return current
      const { missing, used } = match(orphans, comments)
      // Like `confirm`: a comment that confirmed one send cannot confirm another one later.
      const outbox = current.outbox.filter(item => item.page === page || missing.includes(item)).map(item => ({ ...item, listed: [...item.listed, ...used] }))
      const settled = { ...current, outbox }
      return missing.length ? restore(settled, missing, 'a comment was not saved. its text is back in the box.') : settled
    }),
  }
}
