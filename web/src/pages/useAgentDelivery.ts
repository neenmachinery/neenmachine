import { useEffect, useRef, useState } from 'react'
import { AgentRefusal, type Delivery, type Message, sendDelivery } from './agentApi'

type Draft = { text: string; failed?: { body: Delivery; unknown: boolean }; sending?: Delivery; error?: string }

// The shell owns these drafts; switching surfaces only changes which slot is read.
export function useAgentDrafts() {
  const [threads, setThreads] = useState<Map<string, Draft>>(new Map())
  const [newDraft, setNewDraft] = useState<Draft>({ text: '' })
  const pending = useRef(new Set<string | null>())
  return { pending, newPending: !!newDraft.sending,
    get: (id: string | null) => id === null ? newDraft : threads.get(id),
    set(id: string | null, change: Partial<Draft>) {
      if (id === null) setNewDraft((draft) => ({ ...draft, ...change }))
      else setThreads((rows) => new Map(rows).set(id, { text: '', ...rows.get(id), ...change }))
    }, resetNew() {
      if (pending.current.has(null)) return false
      // Clear the composer without losing the original body of an unconfirmed send.
      setNewDraft((draft) => draft.failed?.unknown ? { ...draft, text: '' } : { text: '' })
      return true
    } }
}

export function useAgentDelivery(id: string | null, store: ReturnType<typeof useAgentDrafts>, messages: Message[], canWrite: boolean,
  receive: (id: string, message: Message) => Promise<void>, unavailable: () => void, hostContext: boolean, refreshStatus: () => void) {
  const draft = store.get(id) ?? { text: '' }
  const confirmed = !!draft.failed && messages.some((row) => row.delivery_id === draft.failed?.body.delivery_id && row.state === 'sent')
  const unresolved = messages.find((row) => row.state === 'delivery_unknown' && row.delivery_id)
  const failure = (confirmed ? undefined : draft.failed) ?? (id && unresolved?.delivery_id ? { unknown: true, body: {
    conversation_id: id, text: unresolved.text, delivery_id: unresolved.delivery_id,
    ...(unresolved.context && { context: { kind: unresolved.context.kind, id: unresolved.context.id } }),
  } } : undefined)
  useEffect(() => {
    if (confirmed) store.set(id, {
      failed: undefined, error: '', text: draft.text.trim() === draft.failed?.body.text ? '' : draft.text,
    })
  }, [id, confirmed, draft.failed])

  async function deliver(body: Delivery) {
    if (!canWrite || store.pending.current.has(id)) return
    if (body.context && !hostContext) {
      store.set(id, { error: 'page context is unavailable. check the connection before retrying.' })
      refreshStatus()
      return
    }
    store.pending.current.add(id)
    store.set(id, { ...(failure ? {} : { text: body.text }), sending: body, error: '' })
    try {
      const result = await sendDelivery(body)
      const unknown = result.message.state === 'delivery_unknown'
      const nextFailure = unknown ? { body, unknown } : undefined
      const remaining = !failure ? (unknown ? body.text : '') : !unknown && draft.text.trim() === body.text ? '' : draft.text
      if (id === null) {
        store.set(id, { failed: undefined, text: '' })
        if (nextFailure || remaining) store.set(result.conversation_id, { failed: nextFailure, text: remaining })
      } else store.set(id, { failed: nextFailure, text: remaining })
      await receive(result.conversation_id, result.message)
    } catch (cause) {
      const refused = cause instanceof AgentRefusal
      if (refused && cause.limit && !failure?.unknown) {
        store.set(id, { error: cause.limit, failed: undefined })
        refreshStatus()
        return
      }
      if (refused && cause.code === 'engine_unavailable') unavailable()
      if (refused && cause.code === 'context_unsupported') refreshStatus()
      store.set(id, { error: '', failed: { body, unknown: failure?.unknown === true || !refused } })
    } finally {
      store.pending.current.delete(id)
      store.set(id, { sending: undefined })
    }
  }

  return { text: draft.text, error: draft.error, sending: !!draft.sending, pendingDelivery: draft.sending, deliver, failure,
    edit: (text: string) => store.set(id, { text }), keepEditing: () => {
      if (!store.pending.current.has(id) && !failure?.unknown) store.set(id, { failed: undefined, error: '' })
    } }
}
