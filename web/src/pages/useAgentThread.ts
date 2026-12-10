import { useEffect, useReducer, useRef, useState } from 'react'
import { abortTurn, AgentRefusal, connectionFailureMessage, type AgentEvent, type Approval, type Conversation, type EngineStatus, type Message, readConversation, type Snapshot, type Tool, watchEvents } from './agentApi'

type ThreadState = {
  conversation?: Conversation
  messages: Message[]
  tools: Tool[]
  partial?: { id: string; text: string }
  approvals: Approval[]
  running: boolean
  error: string
  watermark: number
  auditVersion: number
}
type Action = { snapshot: Snapshot } | { eventId: number; event: AgentEvent } | { delivery: Message }
  | { conversation: Conversation } | { error: string }
const initial: ThreadState = { messages: [], tools: [], approvals: [], running: false, error: '', watermark: 0, auditVersion: 0 }

function upsert<T extends { id: string }>(rows: T[], item: T) {
  return rows.some((row) => row.id === item.id) ? rows.map((row) => row.id === item.id ? item : row) : [...rows, item]
}

function commit(state: ThreadState, message: Message) {
  // An SSE confirmation can beat the corresponding HTTP response.
  const confirmed = message.delivery_id && state.messages.some((row) => row.id === message.id && row.state === 'sent')
  return {
    ...state,
    messages: confirmed && message.state === 'delivery_unknown' ? state.messages : upsert(state.messages, message),
    partial: state.partial?.id === message.id ? undefined : state.partial,
    tools: state.tools.filter((row) => row.call_id !== message.tool?.call_id),
  }
}

function applyEvent(state: ThreadState, event: AgentEvent, replay: boolean): ThreadState {
  // The snapshot already includes committed events at its watermark. Only rebuild transient rows on replay.
  if (replay && (!state.running || (event.type !== 'delta' && event.type !== 'tool'))) return state
  switch (event.type) {
    case 'delta':
      return state.messages.some(({ id }) => id === event.key) ? state : {
        ...state, partial: { id: event.key, text: (state.partial?.id === event.key ? state.partial.text : '') + event.text },
      }
    case 'tool': {
      const { tool } = event
      const committed = state.messages.find((message) => message.tool?.call_id === tool.call_id)
      if (committed) return replay ? state : commit(state, { ...committed, tool: { ...committed.tool, ...tool } })
      const tools = state.tools.some(({ call_id }) => call_id === tool.call_id)
        ? state.tools.map((row) => row.call_id === tool.call_id ? { ...row, ...tool } : row) : [...state.tools, tool]
      return { ...state, tools }
    }
    case 'title':
      return state.conversation ? { ...state, conversation: { ...state.conversation, title: event.title } } : state
    case 'message':
      return { ...commit(state, event.message), auditVersion: state.auditVersion + 1 }
    case 'approval':
      return { ...state, approvals: upsert(state.approvals, event.approval), auditVersion: state.auditVersion + 1 }
    case 'turn':
      return { ...state, running: event.running, error: event.running ? '' : event.error ?? state.error,
        partial: event.running ? state.partial : undefined,
        tools: event.running ? state.tools : state.tools.filter((row) => row.status !== 'running'),
        auditVersion: state.auditVersion + 1 }
    default: return state
  }
}

function reduce(state: ThreadState, action: Action): ThreadState {
  if ('event' in action) return applyEvent(state, action.event, action.eventId <= state.watermark)
  if ('delivery' in action) return commit(state, action.delivery)
  if ('conversation' in action) return { ...state, conversation: action.conversation }
  if ('error' in action) return { ...state, error: action.error }
  const { messages, approvals, running, last_event_id, ...conversation } = action.snapshot
  return { ...state, conversation: { ...conversation, running }, messages, approvals, running, watermark: last_event_id, auditVersion: state.auditVersion + 1,
    partial: running && !messages.some(({ id }) => id === state.partial?.id) ? state.partial : undefined,
    tools: running ? state.tools.filter((tool) => !messages.some((row) => row.tool?.call_id === tool.call_id)) : [] }
}

type ThreadSignals = {
  engine: (status: EngineStatus) => void
  approval: (approval: Approval) => void
  reconnect: () => void
  turn: () => void
  changed: () => void
}

// Scope snapshots, events and delayed writes to one selection, without remounting the shell.
export function useAgentThread(id: string | null, signals: ThreadSignals) {
  const [state, commitAction] = useReducer((state: ThreadState, action: Action | 'reset') =>
    action === 'reset' ? initial : reduce(state, action), initial)
  const [connected, setConnected] = useState(false)
  const [connectionIssue, setConnectionIssue] = useState<'snapshot' | 'stream' | 'missing'>()
  const retryConnection = useRef<() => void>(undefined)
  const [aborting, setAborting] = useState(false)
  const [selection, select] = useState(() => ({ id, abortPending: false }))
  const current = useRef(selection)
  current.current = selection
  if (selection.id !== id) {
    select({ id, abortPending: false })
    commitAction('reset')
    setConnected(false)
    setConnectionIssue(undefined)
    setAborting(false)
  }
  const dispatch = (action: Action) => { if (current.current === selection) commitAction(action) }
  const latest = useRef(signals)
  latest.current = signals

  useEffect(() => {
    if (!id) return
    let ctrl = new AbortController()
    let cursor: number | undefined
    let report: ReturnType<typeof setTimeout>
    let retry: ReturnType<typeof setTimeout>
    let delay = 2_000
    type Step = 'snapshot' | 'stream'
    const lastFailure: Partial<Record<Step, string>> = {}

    async function connect(conversationId: string, signal: AbortSignal) {
      let step: Step = 'snapshot'
      try {
        const snapshot = await readConversation(conversationId, signal)
        if (signal.aborted || current.current !== selection) return
        delete lastFailure.snapshot
        dispatch({ snapshot })
        step = 'stream'
        await watchEvents(conversationId, cursor ?? snapshot.last_event_id, signal, () => {
          if (signal.aborted || current.current !== selection) return
          delete lastFailure.stream
          delay = 2_000
          setConnectionIssue(undefined)
          setConnected(true)
        }, (eventId, event) => {
          if (signal.aborted || current.current !== selection) return
          cursor = eventId
          if (eventId > snapshot.last_event_id) {
            if (event.type === 'status') latest.current.engine(event)
            if (event.type === 'turn') latest.current.turn()
            if (event.type === 'approval' && event.approval.conversation_id === conversationId) latest.current.approval(event.approval)
            if (event.type === 'turn' || event.type === 'message' || event.type === 'title' || event.type === 'approval') latest.current.changed()
          }
          if (event.type !== 'approval' || event.approval.conversation_id === conversationId) dispatch({ eventId, event })
        })
      } catch (cause) {
        if (signal.aborted || current.current !== selection) return
        const message = connectionFailureMessage(step, cause)
        // WebKit can reject the stream before pagehide aborts it on reload.
        report = setTimeout(() => {
          if (lastFailure[step] !== message) {
            console.error(`[agent] ${message}`)
            lastFailure[step] = message
          }
          setConnectionIssue(cause instanceof AgentRefusal && cause.code === 'not_found' ? 'missing' : step)
          setConnected(false)
        }, 1_000)
        if (cause instanceof AgentRefusal && cause.code === 'not_found') return
        retry = setTimeout(() => {
          latest.current.reconnect()
          void connect(conversationId, signal)
        }, delay)
        delay = Math.min(delay * 2, 30_000)
      }
    }
    const stop = () => {
      ctrl.abort()
      clearTimeout(report)
      clearTimeout(retry)
    }
    const reconnect = () => {
      stop()
      ctrl = new AbortController()
      delay = 2_000
      setConnected(false)
      latest.current.reconnect()
      void connect(id, ctrl.signal)
    }
    const resume = (event: PageTransitionEvent) => { if (event.persisted && ctrl.signal.aborted) reconnect() }
    retryConnection.current = reconnect
    window.addEventListener('pagehide', stop)
    window.addEventListener('pageshow', resume)
    void connect(id, ctrl.signal)
    return () => {
      retryConnection.current = undefined
      window.removeEventListener('pagehide', stop)
      window.removeEventListener('pageshow', resume)
      stop()
    }
  }, [id])

  async function abort() {
    if (!id || selection.abortPending) return
    selection.abortPending = true
    setAborting(true)
    dispatch({ error: '' })
    try { await abortTurn(id) } catch (cause) {
      dispatch({ error: cause instanceof AgentRefusal ? cause.message : 'abort not confirmed. try again if the turn is still running.' })
    } finally {
      selection.abortPending = false
      if (current.current === selection) setAborting(false)
    }
  }

  return { ...state, connected, connectionIssue, reconnect: () => retryConnection.current?.(), dispatch, abort, aborting }
}
