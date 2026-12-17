// Snapshot, live events and writes of the one main thread (NM-248 S4W, dormant).
import { useEffect, useReducer, useRef, useState } from 'react'
import type { Approval, Decision, Message, Tool } from '../../src/pages/agentApi'
import {
  blockKind, cancelQueued, decideApproval, MainRefusal, type MainEvent, type MainSnapshot, type QueueItem, type QueueState,
  readMain, type RunnerStatus, sendMain, stopRunning, StreamGone, type Warning, watchMain,
} from './agentMainApi'

type State = {
  conversationId?: string; messages: Message[]; tools: Tool[]; partial?: { id: string; text: string }
  approvals: Approval[]; queue: QueueItem[]; active: QueueItem | null; warnings: Warning[]; status: RunnerStatus
  hasOlder: boolean; stoppedFromWeb?: QueueItem
}
type Action = { snapshot: MainSnapshot } | { event: MainEvent }
const initial: State = { messages: [], tools: [], approvals: [], queue: [], active: null, warnings: [], status: { state: 'ready' }, hasOlder: false }

const upsert = <T,>(rows: T[], item: T, same: (row: T) => boolean) =>
  rows.some(same) ? rows.map((row) => same(row) ? item : row) : [...rows, item]

function settleQueue(state: State, next: QueueState): State {
  const { ended } = next
  // Q5: a web stop of an imessage-started turn texts the sender one fixed notice. Show that it went out.
  const stopped = ended?.channel === 'imessage' && ended.reason === 'user_stop' && ended.requested_by === 'web'
    ? (state.active?.event_id === ended.event_id ? state.active : undefined) ?? state.stoppedFromWeb : state.stoppedFromWeb
  const running = !!next.active
  return { ...state, queue: next.queue, active: next.active, stoppedFromWeb: stopped,
    partial: running ? state.partial : undefined, tools: running ? state.tools : state.tools.filter((row) => row.status !== 'running') }
}

function apply(state: State, event: MainEvent): State {
  switch (event.type) {
    case 'message': {
      const { message } = event
      return { ...state, messages: upsert(state.messages, message, (row) => row.id === message.id),
        partial: state.partial?.id === message.id ? undefined : state.partial,
        tools: state.tools.filter((row) => row.call_id !== message.tool?.call_id) }
    }
    case 'delta':
      return state.messages.some(({ id }) => id === event.key) ? state
        : { ...state, partial: { id: event.key, text: (state.partial?.id === event.key ? state.partial.text : '') + event.text } }
    case 'tool': {
      const { tool } = event
      const committed = state.messages.find((row) => row.tool?.call_id === tool.call_id)
      if (committed) return { ...state, messages: state.messages.map((row) => row === committed ? { ...row, tool: { ...row.tool!, ...tool } } : row) }
      return { ...state, tools: upsert(state.tools, { ...state.tools.find((row) => row.call_id === tool.call_id), ...tool }, (row) => row.call_id === tool.call_id) }
    }
    case 'queue': return settleQueue(state, event)
    case 'runner_status': return { ...state, status: event.status }
    case 'approval': return { ...state, approvals: upsert(state.approvals, event.approval, (row) => row.id === event.approval.id) }
    case 'usage_warning': return { ...state, warnings: upsert(state.warnings, event.warning, (row) => row.id === event.warning.id) }
  }
}

function reduce(state: State, action: Action | { dismissStop: true }): State {
  if ('dismissStop' in action) return { ...state, stoppedFromWeb: undefined }
  if ('event' in action) return apply(state, action.event)
  const { snapshot } = action
  const running = !!snapshot.active
  return { ...state, conversationId: snapshot.conversation_id, messages: snapshot.messages, approvals: snapshot.approvals,
    queue: snapshot.queue, active: snapshot.active, warnings: snapshot.warnings, status: snapshot.status, hasOlder: snapshot.has_older,
    partial: running && !snapshot.messages.some(({ id }) => id === state.partial?.id) ? state.partial : undefined,
    tools: running ? state.tools.filter((tool) => !snapshot.messages.some((row) => row.tool?.call_id === tool.call_id)) : [] }
}

export type Link = 'connecting' | 'live' | 'reconnecting'
// D7: a retryable 503 resends the same delivery after 1 s, doubling to at most 15 s.
export const retryDelay = (attempt: number) => Math.min(1_000 * 2 ** attempt, 15_000)
export type Outgoing = { text: string; delivery_id: string; retrying: boolean; unconfirmed: boolean; attempt: number; retryAt?: number }

const refusals: Record<string, string> = {
  daily_event_limit: 'daily limit reached; resets at 00:00 UTC. send again after the reset.',
  tree_budget_exhausted: 'daily limit reached; resets at 00:00 UTC. send again after the reset.',
}

function useDelivery() {
  const [text, setText] = useState('')
  const [outgoing, setOutgoing] = useState<Outgoing>()
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const timer = useRef<ReturnType<typeof setTimeout>>(undefined)
  const live = useRef(true)
  useEffect(() => () => { live.current = false; clearTimeout(timer.current) }, [])

  function giveBack(body: Outgoing, message: string) {
    setOutgoing(undefined)
    setText(body.text)
    setError(message)
  }

  async function attempt(body: Outgoing) {
    setOutgoing({ ...body, retryAt: undefined })
    try {
      const receipt = await sendMain({ text: body.text, delivery_id: body.delivery_id })
      if (!live.current) return
      if (receipt.state === 'refused') return giveBack(body, refusals[receipt.reason ?? ''] ?? `not accepted (${receipt.reason ?? 'refused'}).`)
      setOutgoing(undefined)
      setText('')
      setError('')
      setNotice(receipt.position ? `queued, position ${receipt.position}.` : 'sent.')
    } catch (cause) {
      if (!live.current) return
      const refused = cause instanceof MainRefusal
      if (refused && !(cause.code === 'engine_unavailable' && cause.retryable)) {
        const reason = cause.code === 'engine_unavailable' ? `engine unavailable (${cause.message})`
          : cause.status === 429 ? `rate limit reached. ${cause.message}` : cause.message
        // A refusal is final for this delivery id; a later send gets a new one.
        return giveBack(body, reason)
      }
      // A retryable 503, or no answer at all: the same delivery id makes the resend idempotent.
      const next = { ...body, retrying: true, unconfirmed: body.unconfirmed || !refused, attempt: body.attempt + 1 }
      const wait = retryDelay(body.attempt)
      setOutgoing({ ...next, retryAt: Date.now() + wait })
      timer.current = setTimeout(() => void attempt(next), wait)
    }
  }

  return {
    text, outgoing, error, notice,
    edit(value: string) { if (!outgoing) { setText(value); setError(''); setNotice('') } },
    send() {
      const value = text.trim()
      if (outgoing || !value) return
      setNotice('')
      void attempt({ text: value, delivery_id: crypto.randomUUID(), retrying: false, unconfirmed: false, attempt: 0 })
    },
    // Keep the text; an unconfirmed delivery may already be queued, so say so.
    stopRetrying() {
      if (!outgoing) return
      clearTimeout(timer.current)
      giveBack(outgoing, outgoing.unconfirmed ? 'stopped retrying. the message may already be queued: check the queue before sending again.' : 'stopped retrying.')
    },
  }
}

export function useMainThread() {
  const [state, dispatch] = useReducer(reduce, initial)
  const [link, setLink] = useState<Link>('connecting')
  const [loadError, setLoadError] = useState('')
  // A lost decision may have landed: read the approvals again, without replacing the live thread state.
  const reloadApprovals = useRef<() => void>(() => {})
  const delivery = useDelivery()
  const [queueBusy, setQueueBusy] = useState<ReadonlySet<string>>(new Set())
  const [queueError, setQueueError] = useState('')
  const [approvalBusy, setApprovalBusy] = useState<Set<string>>(new Set())
  const [approvalError, setApprovalError] = useState('')

  useEffect(() => {
    const stop = new AbortController()
    let cursor: number | undefined
    let fresh = true
    let delay = 1_000
    let retry: ReturnType<typeof setTimeout>
    async function connect() {
      try {
        if (fresh || cursor === undefined) {
          const snapshot = await readMain(stop.signal)
          if (stop.signal.aborted) return
          dispatch({ snapshot })
          setLoadError('')
          cursor = snapshot.last_event_id
          fresh = false
        }
        // Resume from the last applied id: the stream sends only later events, so nothing is applied twice.
        await watchMain(cursor, stop.signal, () => { delay = 1_000; setLink('live') }, (id, event) => {
          cursor = id
          dispatch({ event })
        })
      } catch (cause) {
        if (stop.signal.aborted) return
        if (cause instanceof StreamGone) fresh = true
        if (cursor === undefined) setLoadError('cannot load the main thread.')
        setLink('reconnecting')
        retry = setTimeout(() => void connect(), delay)
        delay = Math.min(delay * 2, 15_000)
      }
    }
    reloadApprovals.current = () => void readMain(stop.signal).then((snapshot) => {
      if (!stop.signal.aborted) snapshot.approvals.forEach((approval) => dispatch({ event: { type: 'approval', approval } }))
    }, () => {})
    void connect()
    return () => { stop.abort(); clearTimeout(retry) }
  }, [])

  async function queueAction(item: QueueItem, action: 'cancel' | 'stop') {
    if (queueBusy.has(item.event_id)) return
    setQueueBusy((rows) => new Set(rows).add(item.event_id))
    setQueueError('')
    try { await (action === 'cancel' ? cancelQueued : stopRunning)(item.event_id) } catch (cause) {
      const code = cause instanceof MainRefusal ? cause.code : ''
      setQueueError(code === 'not_queued' ? 'that message already started. stop it instead.'
        : code === 'not_running' ? 'that turn already ended.'
        : cause instanceof MainRefusal ? cause.message : `${action} not confirmed. check the queue before trying again.`)
    } finally {
      // The queue event from the stream moves the item; there is nothing to reread.
      setQueueBusy((rows) => { const next = new Set(rows); next.delete(item.event_id); return next })
    }
  }

  const pending = state.approvals.filter((row) => row.state === 'pending')
  // The shape of the legacy approvals owner, so the unchanged ApprovalCard renders main-thread approvals.
  const approvals = {
    pending, settled: new Map(state.approvals.filter((row) => row.state !== 'pending').map((row) => [row.id, row])),
    busy: approvalBusy, error: approvalError, readError: '',
    receive: (approval: Approval) => dispatch({ event: { type: 'approval', approval } }),
    refresh: () => reloadApprovals.current(),
    async decide(approval: Approval, decision: Decision) {
      if (approval.state !== 'pending' || approvalBusy.has(approval.id)) return
      setApprovalBusy((rows) => new Set(rows).add(approval.id))
      setApprovalError('')
      try {
        dispatch({ event: { type: 'approval', approval: await decideApproval(approval.id, decision) } })
      } catch (cause) {
        setApprovalError(cause instanceof MainRefusal ? cause.message : 'decision not confirmed. check the approval before retrying.')
        reloadApprovals.current()
      } finally {
        setApprovalBusy((rows) => { const next = new Set(rows); next.delete(approval.id); return next })
      }
    },
  }

  return {
    ...state, kind: blockKind(state.status), link, loadError, delivery, approvals,
    queueBusy, queueError, cancel: (item: QueueItem) => queueAction(item, 'cancel'), stop: (item: QueueItem) => queueAction(item, 'stop'),
    dismissStopNotice: () => dispatch({ dismissStop: true }),
  }
}
export type MainThread = ReturnType<typeof useMainThread>
