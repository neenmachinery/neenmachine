import { useCallback, useLayoutEffect, useMemo, useRef, useState, type UIEvent } from 'react'
import { Markdown, MarkdownCopy } from '../Markdown'
import { Glyph, IconButton, Note, readingStyle, StateMessage } from '../ui'
import { type Message, type Tool } from './agentApi'
import { ActivityGroup, type DetailCache, type Disclosures, type ReadStep } from './AgentSteps'
type Row = { type: 'message'; message: Message } | { type: 'tools'; key: string; tools: Tool[] }

function groupRows(messages: Message[], tools: Tool[]) {
  const rows: Row[] = []
  let activity: Extract<Row, { type: 'tools' }> | undefined
  // One group per run of steps between other rows, keyed by its first step: call ids are the same live and committed,
  // so the group keeps its node (and focus) when the turn's user row is committed before it.
  const add = (tool: Tool) => {
    if (!activity) {
      activity = { type: 'tools', key: `tool:${tool.call_id}`, tools: [] }
      rows.push(activity)
    }
    activity.tools.push(tool)
  }
  for (const message of messages) {
    if (message.tool) add(message.tool)
    else {
      rows.push({ type: 'message', message })
      activity = undefined
    }
  }
  // A live call can outlast the arrival of a later committed call.
  tools.forEach(add)
  return rows
}

const followDistance = 48

// Follows the bottom while the view is there, for new content only: a disclosure the user opens (and what it loads) grows
// the list in place. `content` changes when rows arrive or the streamed reply grows.
function useScrollFollow(hasRows: boolean, content: number) {
  const scroll = useRef<HTMLDivElement>(null)
  const list = useRef<HTMLOListElement>(null)
  const follow = useRef(true)
  const hold = useRef(false)
  const measuredBottom = useRef(0)
  const [showJump, setShowJump] = useState(false)

  useLayoutEffect(() => {
    const box = scroll.current
    if (!box || !list.current) return
    const resize = () => {
      const bottom = Math.max(0, box.scrollHeight - box.clientHeight)
      // Measure against the old bottom: growth is not a scroll away from the latest reply.
      if (follow.current && !hold.current) {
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
    // A click on a summary (also Enter or Space) is a user toggle.
    const toggle = (event: MouseEvent) => { if ((event.target as Element).closest('summary')) hold.current = true }
    const rows = list.current
    rows.addEventListener('click', toggle, true)
    return () => {
      observer.disconnect()
      rows.removeEventListener('click', toggle, true)
    }
  }, [hasRows])
  // Runs before the observer sees the new size.
  useLayoutEffect(() => { hold.current = false }, [content])

  function onScroll(event: UIEvent<HTMLDivElement>) {
    const box = event.currentTarget
    const bottom = box.scrollHeight - box.clientHeight
    const previous = Math.min(measuredBottom.current, bottom)
    follow.current = previous - box.scrollTop <= followDistance
    setShowJump(!follow.current)
  }

  function jumpToBottom() {
    const box = scroll.current!
    follow.current = true
    hold.current = false
    box.focus({ preventScroll: true })
    box.scrollTop = box.scrollHeight
    setShowJump(false)
  }

  return { scroll, list, showJump: hasRows && showJump, onScroll, jumpToBottom }
}

export type TranscriptView = {
  messages: Message[]; tools: Tool[]; partial?: { id: string; text: string }; running: boolean; loaded: boolean
}

// Which disclosures are open, by call id. Everything starts closed; the state outlives a row's live-to-committed swap.
function useDisclosures(): Disclosures {
  const [open, setOpenIds] = useState<ReadonlySet<string>>(() => new Set())
  const setOpen = useCallback((change: string | readonly string[], value: boolean) => setOpenIds((ids) => {
    const changed = (typeof change === 'string' ? [change] : change).filter((id) => ids.has(id) !== value)
    if (!changed.length) return ids
    const next = new Set(ids)
    for (const id of changed) {
      if (value) next.add(id)
      else next.delete(id)
    }
    return next
  }), [])
  return useMemo(() => ({ isOpen: (id: string) => open.has(id), setOpen }), [open, setOpen])
}

export function AgentTranscript({ view, sending, readStep }: { view: TranscriptView; sending: boolean; readStep?: ReadStep }) {
  const { messages, tools, partial, running, loaded } = view
  const disclosures = useDisclosures()
  const [cache] = useState<DetailCache>(() => new Map())
  const rows = groupRows(messages, tools)
  const tail = rows.at(-1)
  const thinking = !partial && (running || sending) && tail?.type === 'message'
    && tail.message.role === 'user'
  if (partial) rows.push({ type: 'message', message: { ...partial, role: 'assistant', state: null, tool: null, delivery_id: null } })

  const hasRows = rows.length > 0
  const content = messages.length + tools.length + (partial?.text.length ?? 0) + (thinking ? 1 : 0)
  const { scroll, list, showJump, onScroll, jumpToBottom } = useScrollFollow(hasRows, content)

  return <div className="relative flex min-h-0 flex-1"><div className="agent-history relative flex min-h-0 flex-1 flex-col overflow-auto overscroll-contain [overflow-anchor:none] [scrollbar-gutter:stable] focus-visible:-outline-offset-[8px]" ref={scroll} role="region" aria-label="message history" tabIndex={0}
    onScroll={onScroll}>
    {hasRows ? <ol className="mx-auto my-0 box-border flex w-full max-w-[46rem] flex-none list-none flex-col gap-[26px] px-gutter pt-[28px] pb-[44px] [.agent-dock_&]:gap-[18px] [.agent-dock_&]:pt-[18px] [.agent-dock_&]:pb-[28px] [@media(max-width:700px)]:gap-[20px] [@media(max-width:700px)]:pt-[18px] [@media(max-width:700px)]:pb-[28px]" role="list" ref={list}>
      {rows.map((row) => {
        if (row.type === 'tools') return <ActivityGroup key={row.key} tools={row.tools} read={readStep} cache={cache} disclosures={disclosures} />
        const { message } = row
        if (message.role === 'assistant') {
          const streaming = message.id === partial?.id
          return <li className="agent-assistant group w-full min-w-0" key={message.id}>
            <span className="sr-only">Assistant</span>
            <Markdown text={message.text} agent streaming={streaming} />
            {!streaming && message.text && <div className="w-fit [@media(hover:hover)_and_(pointer:fine)]:not-has-[.agent-copy-status:not(:empty)]:opacity-0 [@media(hover:hover)_and_(pointer:fine)]:group-hover:opacity-100 [@media(hover:hover)_and_(pointer:fine)]:group-focus-within:opacity-100 motion-safe:[@media(hover:hover)_and_(pointer:fine)]:transition-opacity motion-safe:[@media(hover:hover)_and_(pointer:fine)]:duration-120 motion-safe:[@media(hover:hover)_and_(pointer:fine)]:ease-out group-focus-within:duration-0"><MarkdownCopy source={message.text} label="Copy message" /></div>}
          </li>
        }
        if (message.role === 'notice') return <li className="agent-notice min-w-0" key={message.id}>
          <Note tone="warn" label="Notice" className="my-0!"><p className="whitespace-pre-wrap">{message.text}</p></Note>
        </li>
        return <li className="agent-user grid min-w-0 max-w-[min(82%,38rem)] justify-items-end gap-[4px] self-end wrap-anywhere" key={message.id}>
          <span className="sr-only">You</span>
          {message.context && <span className="m-0 inline-block rounded-control bg-hover px-2 py-0.5 font-mono text-[12px]/[18px] text-muted">{message.context.label}</span>}
          {message.text && <p className={`agent-user-text m-0 whitespace-pre-wrap bg-selected px-4 py-2.5 ${readingStyle}`}>{message.text}</p>}
        </li>
      })}
      {thinking && <li className="-mt-[14px] min-w-0 font-mono text-[13px]/[20px] text-muted [&>div]:flex [&>div]:min-h-[30px] [&>div]:items-center [&>div]:gap-[6px]"><div role="status"><span className="agent-spinner size-[13px] flex-none rounded-[50%] border border-(--color-line-control) border-t-fg motion-safe:animate-spin motion-safe:[animation-duration:750ms] motion-reduce:border-fg" aria-hidden="true" />Thinking…</div></li>}
    </ol> : !loaded && <div className="m-auto px-gutter text-center"><StateMessage message="loading main thread…" /></div>}
  </div>{showJump && <IconButton className="absolute start-1/2 bottom-[8px] z-1 -translate-x-1/2 bg-toolbar [&>.glyph]:rotate-180" aria-label="Jump to bottom" title="Jump to bottom" onClick={jumpToBottom}><Glyph name="up" /></IconButton>}</div>
}
