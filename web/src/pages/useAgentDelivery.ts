import { useEffect, useRef, useState } from 'react'
import { AgentRefusal, type Delivery, type Message, sendDelivery } from './agentApi'

type Draft = { text: string; failed?: { body: Delivery; unknown: boolean }; sending?: Delivery; error?: string }

// Keep unresolved delivery IDs with their drafts when the operator selects another thread.
export function useAgentDrafts() {
  const [drafts, setDrafts] = useState<Map<string | null, Draft>>(new Map())
  const pending = useRef(new Set<string | null>())
  return { drafts, pending, set(id: string | null, change: Partial<Draft>) {
    setDrafts((rows) => new Map(rows).set(id, { text: '', ...rows.get(id), ...change }))
  } }
}

export function useAgentDelivery(id: string | null, store: ReturnType<typeof useAgentDrafts>, messages: Message[], canWrite: boolean,
  receive: (id: string, message: Message) => Promise<void>, unavailable: () => void, hostContext: boolean, refreshStatus: () => void) {
  const draft = store.drafts.get(id) ?? { text: '' }
  const failedOnServer = messages.find((row) => draft.failed?.body.delivery_id === row.delivery_id)
  const unresolved = messages.some((row) => row.state === 'delivery_unknown')
  useEffect(() => {
    if (failedOnServer?.state === 'sent') store.set(id, {
      failed: undefined, error: '', text: draft.text.trim() === failedOnServer.text ? '' : draft.text,
    })
  }, [failedOnServer])

  async function deliver(body: Delivery) {
    if (!canWrite || store.pending.current.has(id)) return
    if (body.context && !hostContext) {
      store.set(id, { error: 'page context is unavailable. check the connection before retrying.' })
      refreshStatus()
      return
    }
    store.pending.current.add(id)
    store.set(id, { text: body.text, sending: body, error: '' })
    try {
      const result = await sendDelivery(body)
      const unknown = result.message.state === 'delivery_unknown'
      const failure = unknown ? { body, unknown } : undefined
      store.set(id, { failed: id === null ? undefined : failure, ...(unresolved ? {} : { text: '' }) })
      if (id === null && failure) store.set(result.conversation_id, { failed: failure })
      await receive(result.conversation_id, result.message)
    } catch (cause) {
      const refused = cause instanceof AgentRefusal
      if (refused && cause.limit && !draft.failed?.unknown) {
        store.set(id, { error: cause.limit, failed: undefined })
        refreshStatus()
        return
      }
      if (refused && cause.code === 'engine_unavailable') unavailable()
      if (refused && cause.code === 'context_unsupported') refreshStatus()
      store.set(id, { error: refused ? cause.message : '', failed: { body, unknown: draft.failed?.unknown === true || !refused } })
    } finally {
      store.pending.current.delete(id)
      store.set(id, { sending: undefined })
    }
  }

  return { ...draft, sending: !!draft.sending, pendingDelivery: draft.sending, deliver, unresolved, failedOnServer,
    edit: (text: string) => store.set(id, { text }), clearFailure: () => store.set(id, { failed: undefined, error: '' }) }
}
