import { useEffect, useLayoutEffect, useRef, useState, type UIEvent } from 'react'
import { Markdown, MarkdownCopy } from '../Markdown'
import { Button, Glyph, IconButton, StateMessage } from '../ui'
import { ApprovalCard, type Approvals } from './AgentApproval'
import { AgentTime } from './AgentAccounts'
import { type Approval, type AuditEvent, type Message, readAudit, type Tool } from './agentApi'
import { toolWords } from './agentTools'
import { type useAgentDelivery } from './useAgentDelivery'
import { type useAgentThread } from './useAgentThread'

export function AgentAudit({ id, version }: { id: string; version: number }) {
  const [events, setEvents] = useState<AuditEvent[]>()
  const [error, setError] = useState(false)
  const [retry, setRetry] = useState(0)
  useEffect(() => {
    const ctrl = new AbortController()
    void readAudit(id, ctrl.signal).then((rows) => {
      if (!ctrl.signal.aborted) { setEvents(rows); setError(false) }
    }, () => { if (!ctrl.signal.aborted) setError(true) })
    return () => ctrl.abort()
  }, [id, version, retry])
  return <div className="agent-audit" role="region" aria-label="conversation audit" tabIndex={0}>
    {error && <StateMessage role="alert" message="cannot load audit." action={<Button onClick={() => setRetry((n) => n + 1)}>retry audit</Button>} />}
    {events?.length ? <ol>{events.map((row) => <li key={row.id}>
      <div className="agent-audit-facts"><strong>{row.type}</strong><AgentTime at={row.at} /></div>
      <p className="agent-exact">{[row.tool, row.summary, row.decision, row.result].filter(Boolean).join(' · ')}</p>
      {(row.approval_id || row.delivery_id) && <p className="agent-exact agent-audit-ids">
        {[row.approval_id && `approval: ${row.approval_id}`, row.delivery_id && `delivery: ${row.delivery_id}`].filter(Boolean).join(' · ')}
      </p>}
    </li>)}</ol> : !error && <StateMessage message={events ? 'no audit events yet.' : 'loading audit…'} />}
  </div>
}

type Row = { type: 'message'; message: Message } | { type: 'tools'; key: string; tools: Tool[] }

function groupRows(messages: Message[], tools: Tool[]) {
  const rows: Row[] = []
  let activity: Extract<Row, { type: 'tools' }> | undefined
  let turn = 'initial'
  const add = (tool: Tool) => {
    if (!activity) {
      activity = { type: 'tools', key: `tool:${turn}`, tools: [] }
      rows.push(activity)
    }
    activity.tools.push(tool)
  }
  for (const message of messages) {
    if (message.role === 'user') {
      turn = message.id
      activity = undefined
    }
    if (message.tool) add(message.tool)
    else rows.push({ type: 'message', message })
  }
  // A live call can outlast the arrival of a later committed call.
  tools.forEach(add)
  return rows
}

const sourceList = new Intl.ListFormat('en', { style: 'long', type: 'conjunction' })

function toolGroupLabel(
  steps: { words: ReturnType<typeof toolWords> }[],
  active: { words: ReturnType<typeof toolWords> }[],
  pending: boolean,
  failed: number,
) {
  if (pending) return 'Waiting for approval'
  if (active.length) {
    const verbs = [...new Set(active.map(({ words }) => words[0]))]
    return `${sourceList.format(verbs.map((verb, i) => i ? verb.toLowerCase() : verb))}…`
  }
  if (failed) return `${failed} failed`
  if (steps.length === 1) return steps[0].words[1]
  const sources = steps.flatMap(({ words }) => words[2] ? [words[2]] : [])
  return sources.length === steps.length ? `Checked ${sourceList.format([...new Set(sources)])}` : 'Completed work'
}

function ToolGroup({ tools, approvals, cardFor }: { tools: Tool[]; approvals: Approvals; cardFor: (tool: Tool) => Approval | undefined }) {
  const steps = tools.map(tool => ({ tool, words: toolWords(tool.name), approval: cardFor(tool) }))
  const failed = tools.filter(tool => tool.status === 'error').length
  const active = steps.filter(({ tool }) => tool.status === 'running')
  const pending = steps.some(({ approval }) => approval?.state === 'pending')
  const label = toolGroupLabel(steps, active, pending, failed)
  return <li className="agent-tool-group"><details open={pending || undefined}>
    <summary>
      {active.length > 0 ? <span className="agent-spinner" aria-hidden="true" />
        : failed ? <span className="agent-step-error" aria-hidden="true">!</span> : <span className="agent-step-done"><Glyph name="done" /></span>}
      <span className="agent-tool-label" title={label}>{label}</span>
      <span className="agent-step-count">· {tools.length} {tools.length === 1 ? 'step' : 'steps'}</span>
      <Glyph name="chevron" />
    </summary>
    <ol className="agent-timeline" role="list">{steps.map(({ tool, words, approval }) => <li key={tool.call_id} className="tool-step">
      <div className="agent-step-line">
        <span>{tool.status === 'running' ? `${words[0]}…` : tool.status === 'error' ? words[0] : words[1]}</span>
        <span className={tool.status === 'error' ? 'agent-step-error' : undefined}>{tool.status === 'error' ? 'failed' : tool.status}</span>
      </div>
      {approval && <ApprovalCard approval={approval} approvals={approvals} />}
    </li>)}</ol>
  </details></li>
}

const followDistance = 48

function useScrollFollow(hasRows: boolean) {
  const scroll = useRef<HTMLDivElement>(null)
  const list = useRef<HTMLOListElement>(null)
  const follow = useRef(true)
  const measuredBottom = useRef(0)
  const [showJump, setShowJump] = useState(false)

  useLayoutEffect(() => {
    const box = scroll.current
    if (!box || !list.current) return
    const resize = () => {
      const bottom = Math.max(0, box.scrollHeight - box.clientHeight)
      // Measure against the old bottom: growth is not a scroll away from the latest reply.
      if (follow.current && Math.min(measuredBottom.current, bottom) - box.scrollTop <= followDistance) {
        box.scrollTop = bottom
      }
      measuredBottom.current = bottom
      follow.current = bottom - box.scrollTop <= followDistance
      setShowJump(!follow.current)
    }
    resize()
    const observer = new ResizeObserver(resize)
    observer.observe(box)
    observer.observe(list.current)
    return () => observer.disconnect()
  }, [hasRows])

  function onScroll(event: UIEvent<HTMLDivElement>) {
    const box = event.currentTarget
    const bottom = box.scrollHeight - box.clientHeight
    follow.current = Math.min(measuredBottom.current, bottom) - box.scrollTop <= followDistance
    setShowJump(!follow.current)
  }

  function jumpToBottom() {
    const box = scroll.current!
    follow.current = true
    box.focus({ preventScroll: true })
    box.scrollTop = box.scrollHeight
    setShowJump(false)
  }

  return { scroll, list, showJump: hasRows && showJump, onScroll, jumpToBottom }
}

export function AgentTranscript({ id, thread, draft, approvals, cardFor, canWrite }: {
  id: string; thread: ReturnType<typeof useAgentThread>; draft: ReturnType<typeof useAgentDelivery>; approvals: Approvals
  cardFor: (tool: Tool) => Approval | undefined; canWrite: boolean
}) {
  const { messages, tools, partial, conversation, running } = thread
  const pending = draft.pendingDelivery
  const echo: Message | undefined = pending && !messages.some(row => row.delivery_id === pending.delivery_id)
    ? { id: pending.delivery_id, role: 'user', text: pending.text, state: null, delivery_id: pending.delivery_id, tool: null }
    : undefined
  const rows = groupRows(echo ? [...messages, echo] : messages, tools)
  const tail = rows.at(-1)
  const thinking = !partial && (running || draft.sending) && tail?.type === 'message'
    && tail.message.role === 'user'
  if (partial) rows.push({ type: 'message', message: { ...partial, role: 'assistant', state: null, tool: null, delivery_id: null } })

  const hasRows = rows.length > 0
  const { scroll, list, showJump, onScroll, jumpToBottom } = useScrollFollow(hasRows)

  return <div className="agent-transcript-pane"><div className="chat-scroll agent-history" ref={scroll} role="region" aria-label="message history" tabIndex={0}
    onScroll={onScroll}>
    {hasRows ? <ol className="agent-transcript" role="list" ref={list}>
      {rows.map((row) => {
        if (row.type === 'tools') return <ToolGroup key={row.key} tools={row.tools} approvals={approvals} cardFor={cardFor} />
        const { message } = row
        if (message.role === 'assistant') {
          const streaming = message.id === partial?.id
          return <li className="agent-assistant" key={message.id}>
            <span className="sr-only">Assistant</span>
            <Markdown text={message.text} agent streaming={streaming} />
            {!streaming && message.text && <div className="agent-message-actions"><MarkdownCopy source={message.text} label="Copy message" /></div>}
          </li>
        }
        if (message.role === 'notice') return <li className="agent-notice" key={message.id}>
          <strong>Notice</strong><p>{message.text}</p>
        </li>
        return <li className="agent-user" key={message.id}>
          <span className="sr-only">You</span>
          {message.context && <span className="agent-context-label">{message.context.label}</span>}
          {message.text && <p className="agent-user-text">{message.text}</p>}
          {message.state === 'delivery_unknown' && message.delivery_id && <div className="agent-actions agent-delivery">
            <span>delivery unknown</span><Button disabled={!canWrite} busy={draft.sending} onClick={() => void draft.deliver(
              draft.failed?.body.delivery_id === message.delivery_id ? draft.failed.body :
                { conversation_id: id, delivery_id: message.delivery_id!, text: message.text,
                  ...(message.context && { context: { kind: message.context.kind, id: message.context.id } }) })}>retry delivery</Button>
          </div>}
        </li>
      })}
      {thinking && <li className="agent-thinking"><div role="status"><span className="agent-spinner" aria-hidden="true" />Thinking…</div></li>}
    </ol> : !thread.loadError && <div className="agent-empty"><StateMessage message={conversation ? 'no messages yet.' : 'loading conversation…'} /></div>}
  </div>{showJump && <IconButton className="agent-jump" aria-label="Jump to bottom" title="Jump to bottom" onClick={jumpToBottom}><Glyph name="up" /></IconButton>}</div>
}
