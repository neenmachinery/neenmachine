import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { Markdown, MarkdownCopy } from '../Markdown'
import { Button, StateMessage } from '../ui'
import { ApprovalCard, type Approvals } from './AgentApproval'
import { AgentTime } from './AgentHeader'
import { type Approval, type AuditEvent, type Message, readAudit, type Tool } from './agentApi'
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

function ToolText({ tool }: { tool: Tool }) {
  return <><div className="chat-byline"><strong>{tool.name}</strong><span>{tool.status}</span></div>
    {tool.summary && <p className="chat-text">{tool.summary}</p>}</>
}

type Row = { type: 'message'; message: Message } | { type: 'tools'; key: string; tools: Tool[] }

function groupRows(messages: Message[], tools: Tool[]) {
  const rows: Row[] = []
  const add = (tool: Tool) => {
    const last = rows.at(-1)
    if (last?.type === 'tools') last.tools.push(tool)
    else rows.push({ type: 'tools', key: `tool:${tool.call_id}`, tools: [tool] })
  }
  for (const message of messages) {
    if (message.tool) add(message.tool)
    else rows.push({ type: 'message', message })
  }
  tools.forEach(add)
  return rows
}

function ToolGroup({ tools, showTool, cardFor }: { tools: Tool[]; showTool: (tool: Tool) => ReactNode; cardFor: (tool: Tool) => Approval | undefined }) {
  const failed = tools.filter((tool) => tool.status === 'error').length
  const pending = tools.some((tool) => cardFor(tool)?.state === 'pending')
  return <li className="chat-bubble agent-tool-group"><details>
    <summary>
      <strong>used {tools.length} {tools.length === 1 ? 'tool' : 'tools'}</strong>
      {failed > 0 && <span className="agent-error">{failed} failed</span>}
      {pending && <span className="agent-needs">needs approval</span>}
      <span className="agent-tool-names">{[...new Set(tools.map((tool) => tool.name))].join(', ')}</span>
    </summary>
    <ol>{tools.map((tool) => <li key={tool.call_id} className={`chat-bubble${cardFor(tool) ? ' agent-tool-approval' : ''}`}>{showTool(tool)}</li>)}</ol>
  </details></li>
}

export function AgentTranscript({ id, thread, draft, approvals, cardFor, canWrite }: {
  id: string; thread: ReturnType<typeof useAgentThread>; draft: ReturnType<typeof useAgentDelivery>; approvals: Approvals
  cardFor: (tool: Tool) => Approval | undefined; canWrite: boolean
}) {
  const { messages, tools, partial, conversation } = thread
  const scroll = useRef<HTMLDivElement>(null)
  const follow = useRef(true)
  useLayoutEffect(() => {
    if (follow.current && scroll.current) scroll.current.scrollTop = scroll.current.scrollHeight
  }, [messages, partial, tools])

  const showTool = (tool: Tool) => {
    const approval = cardFor(tool)
    return <><ToolText tool={tool} />{approval && <ApprovalCard approval={approval} approvals={approvals} />}</>
  }
  const rows = groupRows(messages, tools)
  if (partial) rows.push({ type: 'message', message: { ...partial, role: 'assistant', state: null, tool: null, delivery_id: null } })
  return <div className="chat-scroll agent-history" ref={scroll} role="region" aria-label="message history" tabIndex={0}
    onScroll={(event) => {
      const box = event.currentTarget
      follow.current = box.scrollHeight - box.clientHeight - box.scrollTop < 32
    }}>
    {rows.length ? <ol className="agent-transcript" role="list">
      {rows.map((row) => {
        if (row.type === 'tools') return <ToolGroup key={row.key} tools={row.tools} showTool={showTool} cardFor={cardFor} />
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
    </ol> : !thread.loadError && <div className="agent-empty"><StateMessage message={conversation ? 'no messages yet.' : 'loading conversation…'} /></div>}
  </div>
}
