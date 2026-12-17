// Snapshot, live events and writes of the one main thread (NM-248).
import { useEffect, useReducer, useRef, useState } from 'react'
import type { Approval, ContextRef, Decision, Message, Tool } from './agentApi'
import {
  blockKind, cancelQueued, decideApproval, type Ended, limitReached, MainRefusal, type MainEvent, type MainSnapshot, type QueueItem,
  type QueueState, readMain, type RunnerStatus, sendMain, stopRunning, StreamGone, type Warning, watchMain,
} from './agentMainApi'

type State = {
  conversationId?: string; messages: Message[]; tools: Tool[]; partial?: { id: string; text: string }
  approvals: Approval[]; queue: QueueItem[]; active: QueueItem | null; warnings: Warning[]; status: RunnerStatus
  hasOlder: boolean; stoppedFromWeb?: Ended
  // The last turn a stop ended, for one polite line; a new object each time, so the same preview is said again.
  stopped?: { preview: string }
}
type Action = { snapshot: MainSnapshot } | { event: MainEvent } | { dismissStop: true } | { cancelled: string }
const initial: State = { messages: [], tools: [], approvals: [], queue: [], active: null, warnings: [], status: { state: 'ready' }, hasOlder: false }

const upsert = <T,>(rows: T[], item: T, same: (row: T) => boolean) =>
  rows.some(same) ? rows.map((row) => same(row) ? item : row) : [...rows, item]

function settleQueue(state: State, next: QueueState): State {
  const { ended } = next
  // Q5: a web stop of an imessage-started turn texts the sender one fixed notice. Show that it went out; `ended` alone says so.
  const stopped = ended?.channel === 'imessage' && ended.reason === 'user_stop' && ended.requested_by === 'web' ? ended : state.stoppedFromWeb
  const running = !!next.active
  const stoppedItem = ended?.reason === 'user_stop'
    ? [state.active, ...state.queue].find((row) => row?.event_id === ended.event_id) : undefined
  return { ...state, queue: next.queue, active: next.active, stoppedFromWeb: stopped,
    stopped: stoppedItem ? { preview: stoppedItem.preview } : state.stopped,
    partial: running ? state.partial : undefined, tools: running ? state.tools : state.tools.filter((row) => row.status !== 'running') }
}

function apply(state: State, event: MainEvent): State {
  switch (event.type) {
    case 'message': {
      const { message } = event
      return { ...state, messages: upsert(state.messages, message, (row) => row.id === message.id),
        partial: message.role === 'assistant' ? undefined : state.partial,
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

function reduce(state: State, action: Action): State {
  if ('dismissStop' in action) return { ...state, stoppedFromWeb: undefined }
  // A confirmed cancel: the item is gone even before the stream's queue event (which may be late while reconnecting).
  if ('cancelled' in action) return { ...state, queue: state.queue.filter((item) => item.event_id !== action.cancelled) }
  if ('event' in action) return apply(state, action.event)
  const { snapshot } = action
  const running = !!snapshot.active
  return { ...state, conversationId: snapshot.conversation_id, messages: snapshot.messages, approvals: snapshot.approvals,
    queue: snapshot.queue, active: snapshot.active, warnings: snapshot.warnings, status: snapshot.status, stoppedFromWeb: snapshot.stopped_from_web, hasOlder: snapshot.has_older,
    partial: running && !snapshot.messages.some(({ id }) => id === state.partial?.id) ? state.partial : undefined,
    tools: running ? state.tools.filter((tool) => !snapshot.messages.some((row) => row.tool?.call_id === tool.call_id)) : [] }
}

export type Link = 'connecting' | 'live' | 'reconnecting'
// D7: a retryable 503 resends the same delivery after 1 s, doubling to at most 15 s.
export const retryDelay = (attempt: number) => Math.min(1_000 * 2 ** attempt, 15_000)
export type Outgoing = { text: string; delivery_id: string; retrying: boolean; unconfirmed: boolean; attempt: number; retryAt?: number; context?: ContextRef }

// Fixed copy per error code; the server's detail is never shown, so it cannot repeat the code or leak internals.
const sendErrorText = (cause: MainRefusal) => cause.code === 'engine_unavailable' ? 'sending is off: the engine is unavailable. your draft is kept.'
  : cause.status === 429 ? 'too many messages in a minute. wait a moment, then send again. your draft is kept.'
  : `not sent (${cause.code || cause.status}). your draft is kept.`
const queueErrorText = (cause: unknown, action: 'cancel' | 'stop') => !(cause instanceof MainRefusal)
  ? `${action} not confirmed. check the queue before trying again.`
  : cause.code === 'not_queued' ? 'that message is no longer queued.'
  : cause.code === 'not_running' ? 'that turn already ended.'
  : cause.status === 429 ? 'too many requests. wait a moment, then try again.'
  : `${action} refused (${cause.code || cause.status}).`
const decisionErrorText = (cause: unknown) => !(cause instanceof MainRefusal) ? 'decision not confirmed. check the approval before retrying.'
  : `decision refused (${cause.code || cause.status}).`

const refusal = (reason: string | null | undefined) => reason === 'daily_event_limit' || reason === 'tree_budget_exhausted'
  ? `${limitReached(reason)}; resets at 00:00 UTC. send again after the reset.` : `not accepted (${reason ?? 'refused'}).`

function useDelivery() {
  const [text, setText] = useState('')
  const [outgoing, setOutgoing] = useState<Outgoing>()
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const timer = useRef<ReturnType<typeof setTimeout>>(undefined)
  // The delivery this page still owns. An attempt whose id no longer matches (stopped, given back, or done) does nothing.
  const current = useRef<string>(undefined)
  useEffect(() => () => { current.current = undefined; clearTimeout(timer.current) }, [])

  function giveBack(body: Outgoing, message: string) {
    current.current = undefined
    setOutgoing(undefined)
    setText(body.text)
    setError(message)
  }

  async function attempt(body: Outgoing) {
    setOutgoing({ ...body, retryAt: undefined })
    try {
      const receipt = await sendMain({ text: body.text, delivery_id: body.delivery_id, context: body.context })
      if (current.current !== body.delivery_id) return
      if (receipt.state === 'refused') return giveBack(body, refusal(receipt.reason))
      current.current = undefined
      setOutgoing(undefined)
      setText('')
      setError('')
      setNotice(receipt.position != null ? `queued, position ${receipt.position + 1}.` : 'sent.')
    } catch (cause) {
      if (current.current !== body.delivery_id) return
      const refused = cause instanceof MainRefusal
      // A refusal is final for this delivery id; a later send gets a new one.
      if (refused && !(cause.code === 'engine_unavailable' && cause.retryable)) return giveBack(body, sendErrorText(cause))
      // A retryable 503, or no answer at all: the same delivery id makes the resend idempotent.
      const next = { ...body, retrying: true, unconfirmed: body.unconfirmed || !refused, attempt: body.attempt + 1 }
      const wait = retryDelay(body.attempt)
      setOutgoing({ ...next, retryAt: Date.now() + wait })
      timer.current = setTimeout(() => { if (current.current === next.delivery_id) void attempt(next) }, wait)
    }
  }

  return {
    text, outgoing, error, notice,
    edit(value: string) { if (!outgoing) { setText(value); setError(''); setNotice('') } },
    send(context?: ContextRef) {
      const value = text.trim()
      if (current.current || !value) return
      setNotice('')
      const delivery_id = crypto.randomUUID()
      current.current = delivery_id
      void attempt({ text: value, delivery_id, retrying: false, unconfirmed: false, attempt: 0, context })
    },
    // Only while a retry waits. Keep the text; an unconfirmed delivery may already be queued, so say so.
    stopRetrying() {
      if (!outgoing?.retryAt) return
      clearTimeout(timer.current)
      giveBack(outgoing, outgoing.unconfirmed ? 'stopped retrying. the message may already be queued: check the queue before sending again.' : 'stopped retrying.')
    },
  }
}

export function useMainThread(enabled: boolean) {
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
  // One polite line that confirms a queue or approval write; the row it names is gone by then.
  const [announcement, setAnnouncement] = useState('')

  useEffect(() => {
    if (!enabled) return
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
          if (event) dispatch({ event })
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
  }, [enabled])

  // Writes in flight, read synchronously: a second key press before the next render must not send a second write.
  const inFlight = useRef(new Set<string>())
  const stoppedLine = state.stopped
  useEffect(() => { if (stoppedLine) setAnnouncement(`stopped: ${stoppedLine.preview.slice(0, 80)}`) }, [stoppedLine])

  // True when the row is settled: the server confirmed the write, or (409 not_queued) the row was already gone.
  async function queueAction(item: QueueItem, action: 'cancel' | 'stop') {
    const key = `queue:${item.event_id}`
    if (inFlight.current.has(key)) return false
    inFlight.current.add(key)
    setQueueBusy((rows) => new Set(rows).add(item.event_id))
    setQueueError('')
    try {
      await (action === 'cancel' ? cancelQueued : stopRunning)(item.event_id)
      if (action === 'cancel') dispatch({ cancelled: item.event_id })
      setAnnouncement(`${action === 'cancel' ? 'cancelled' : 'stopping'}: ${item.preview.slice(0, 80)}`)
      return true
    } catch (cause) {
      setQueueError(queueErrorText(cause, action))
      // The server no longer has it queued: drop the stale row so its cancel cannot be pressed again.
      if (cause instanceof MainRefusal && cause.code === 'not_queued') {
        dispatch({ cancelled: item.event_id })
        return true
      }
      return false
    } finally {
      // The queue event from the stream moves the item; there is nothing to reread.
      inFlight.current.delete(key)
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
    // True when the server confirmed the decision.
    async decide(approval: Approval, decision: Decision) {
      const key = `approval:${approval.id}`
      if (approval.state !== 'pending' || inFlight.current.has(key)) return false
      inFlight.current.add(key)
      setApprovalBusy((rows) => new Set(rows).add(approval.id))
      setApprovalError('')
      try {
        dispatch({ event: { type: 'approval', approval: await decideApproval(approval.id, decision) } })
        setAnnouncement(decision === 'approve' ? 'approved' : 'denied')
        return true
      } catch (cause) {
        setApprovalError(decisionErrorText(cause))
        reloadApprovals.current()
        return false
      } finally {
        inFlight.current.delete(key)
        setApprovalBusy((rows) => { const next = new Set(rows); next.delete(approval.id); return next })
      }
    },
  }

  return {
    ...state, kind: blockKind(state.status), link, loadError, delivery, approvals, announcement,
    queueBusy, queueError, cancel: (item: QueueItem) => queueAction(item, 'cancel'), stop: (item: QueueItem) => queueAction(item, 'stop'),
    dismissStopNotice: () => dispatch({ dismissStop: true }),
  }
}
export type MainThread = ReturnType<typeof useMainThread>
