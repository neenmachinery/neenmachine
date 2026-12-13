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
  return <div className="min-h-0 flex-1 overflow-auto" role="region" aria-label="conversation audit" tabIndex={0}>
    {error && <StateMessage role="alert" message="cannot load audit." action={<Button onClick={() => setRetry((n) => n + 1)}>retry audit</Button>} />}
    {events?.length ? <ol className="m-0 list-none p-0">{events.map((row) => <li className="border-b border-line-soft px-gutter py-[12px]" key={row.id}>
      <div className="flex flex-wrap items-baseline gap-x-[12px] gap-y-[6px] justify-between [&>time]:font-mono [&>time]:text-[12px]/[18px] [&>time]:tabular-nums [&>time]:text-muted"><strong>{row.type}</strong><AgentTime at={row.at} /></div>
      <p className="mx-0 mt-[3px] mb-0 whitespace-pre-wrap wrap-anywhere">{[row.tool, row.summary, row.decision, row.result].filter(Boolean).join(' · ')}</p>
      {(row.approval_id || row.delivery_id) && <p className="mx-0 mt-[3px] mb-0 whitespace-pre-wrap wrap-anywhere font-mono text-[12px]/[18px] tabular-nums text-muted">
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
  return <li className="agent-tool-group -mt-[14px] min-w-0 font-mono text-[13px]/[20px] text-muted"><details open={pending || undefined}>
    <summary className="flex min-h-target-pointer w-fit max-w-full cursor-pointer list-none items-center gap-[6px] whitespace-nowrap rounded-control px-[4px] pointer-coarse:min-h-target-coarse hover:bg-hover hover:text-fg [&::-webkit-details-marker]:hidden [&>.glyph:last-child]:size-[13px] [&>.glyph:last-child]:flex-none [details[open]>&>.glyph:last-child]:rotate-90 motion-safe:[@media(hover:hover)_and_(pointer:fine)]:[&:hover:not(:focus-visible)>.glyph:last-child]:transition-transform motion-safe:[@media(hover:hover)_and_(pointer:fine)]:[&:hover:not(:focus-visible)>.glyph:last-child]:duration-150 motion-safe:[@media(hover:hover)_and_(pointer:fine)]:[&:hover:not(:focus-visible)>.glyph:last-child]:ease-out">
      {active.length > 0 ? <span className="agent-spinner size-[13px] flex-none rounded-[50%] border border-(--color-line-control) border-t-fg motion-safe:animate-spin motion-safe:[animation-duration:750ms] motion-reduce:border-fg" aria-hidden="true" />
        : failed ? <span className="font-medium text-danger" aria-hidden="true">!</span> : <span className="agent-step-done flex text-positive"><Glyph name="done" /></span>}
      <span className="min-w-0 wrap-anywhere" title={label}>{label}</span>
      <span className="flex-none tabular-nums">· {tools.length} {tools.length === 1 ? 'step' : 'steps'}</span>
      <Glyph name="chevron" />
    </summary>
    <ol className="mt-[2px] mr-0 mb-0 ml-[10px] list-none border-l border-line-soft py-0 pr-0 pl-[12px]" role="list">{steps.map(({ tool, words, approval }) => <li key={tool.call_id} className="tool-step">
      <div className="flex items-baseline justify-between gap-[8px] py-[4px] [&>:first-child]:text-fg">
        <span>{tool.status === 'running' ? `${words[0]}…` : tool.status === 'error' ? words[0] : words[1]}</span>
        <span className={tool.status === 'error' ? 'font-medium text-danger' : undefined}>{tool.status === 'error' ? 'failed' : tool.status}</span>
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

export function AgentTranscript({ thread, draft, approvals, cardFor }: {
  thread: ReturnType<typeof useAgentThread>; draft: ReturnType<typeof useAgentDelivery>; approvals: Approvals
  cardFor: (tool: Tool) => Approval | undefined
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

  return <div className="relative flex min-h-0 flex-1"><div className="agent-history relative flex min-h-0 flex-1 flex-col overflow-auto overscroll-contain [overflow-anchor:none] [scrollbar-gutter:stable] focus-visible:-outline-offset-[8px]" ref={scroll} role="region" aria-label="message history" tabIndex={0}
    onScroll={onScroll}>
    {hasRows ? <ol className="mx-auto my-0 box-border flex w-full max-w-[46rem] flex-none list-none flex-col gap-[26px] px-gutter pt-[28px] pb-[44px] [.agent-dock_&]:gap-[18px] [.agent-dock_&]:pt-[18px] [.agent-dock_&]:pb-[28px] [@media(max-width:700px)]:gap-[20px] [@media(max-width:700px)]:pt-[18px] [@media(max-width:700px)]:pb-[28px]" role="list" ref={list}>
      {rows.map((row) => {
        if (row.type === 'tools') return <ToolGroup key={row.key} tools={row.tools} approvals={approvals} cardFor={cardFor} />
        const { message } = row
        if (message.role === 'assistant') {
          const streaming = message.id === partial?.id
          return <li className="agent-assistant group w-full min-w-0" key={message.id}>
            <span className="sr-only">Assistant</span>
            <Markdown text={message.text} agent streaming={streaming} />
            {!streaming && message.text && <div className="w-fit [@media(hover:hover)_and_(pointer:fine)]:not-has-[.agent-copy-status:not(:empty)]:opacity-0 [@media(hover:hover)_and_(pointer:fine)]:group-hover:opacity-100 [@media(hover:hover)_and_(pointer:fine)]:group-focus-within:opacity-100 motion-safe:[@media(hover:hover)_and_(pointer:fine)]:transition-opacity motion-safe:[@media(hover:hover)_and_(pointer:fine)]:duration-120 motion-safe:[@media(hover:hover)_and_(pointer:fine)]:ease-out group-focus-within:duration-0"><MarkdownCopy source={message.text} label="Copy message" /></div>}
          </li>
        }
        if (message.role === 'notice') return <li className="agent-notice wrap-anywhere rounded-panel border border-[color:color-mix(in_srgb,var(--color-orange)_32%,var(--color-canvas))] bg-[color-mix(in_srgb,var(--color-orange)_9%,var(--color-canvas))] px-[12px] py-[10px] text-[13.5px]/[1.5] [&>p]:mx-0 [&>p]:mt-[2px] [&>p]:mb-0 [&>p]:whitespace-pre-wrap" key={message.id}>
          <strong>Notice</strong><p>{message.text}</p>
        </li>
        return <li className="agent-user grid min-w-0 max-w-[min(82%,38rem)] justify-items-end gap-[4px] self-end wrap-anywhere" key={message.id}>
          <span className="sr-only">You</span>
          {message.context && <span className="m-0 inline-block rounded-control bg-hover px-2 py-0.5 font-mono text-[12px]/[18px] text-muted">{message.context.label}</span>}
          {message.text && <p className="agent-user-text m-0 whitespace-pre-wrap rounded-panel bg-selected px-4 py-2.5 font-sans text-[15px]/[24px]">{message.text}</p>}
        </li>
      })}
      {thinking && <li className="-mt-[14px] min-w-0 font-mono text-[13px]/[20px] text-muted [&>div]:flex [&>div]:min-h-[30px] [&>div]:items-center [&>div]:gap-[6px]"><div role="status"><span className="agent-spinner size-[13px] flex-none rounded-[50%] border border-(--color-line-control) border-t-fg motion-safe:animate-spin motion-safe:[animation-duration:750ms] motion-reduce:border-fg" aria-hidden="true" />Thinking…</div></li>}
    </ol> : !conversation && !thread.connectionIssue && <div className="m-auto px-gutter text-center"><StateMessage message="loading conversation…" /></div>}
  </div>{showJump && <IconButton className="absolute start-1/2 bottom-[8px] z-1 -translate-x-1/2 rounded-control border border-(--color-line-control) bg-canvas [&>.glyph]:rotate-180" aria-label="Jump to bottom" title="Jump to bottom" onClick={jumpToBottom}><Glyph name="up" /></IconButton>}</div>
}
