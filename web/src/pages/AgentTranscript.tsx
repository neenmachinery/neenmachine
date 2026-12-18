import { useLayoutEffect, useRef, useState, type RefObject, type UIEvent } from 'react'
import { Markdown, MarkdownCopy } from '../Markdown'
import { Glyph, IconButton, Note, readingStyle, StateMessage } from '../ui'
import { type Message, type Tool } from './agentApi'
import { ActivityGroup, type DetailCache, type ReadStep } from './AgentSteps'
import { type FocusAnchor, useTranscriptDisclosures } from './useTranscriptDisclosures'
type Row = { type: 'message'; message: Message } | { type: 'tools'; key: string; tools: Tool[] }

function groupRows(messages: Message[], tools: Tool[]) {
  const rows: Row[] = []
  let activity: Extract<Row, { type: 'tools' }> | undefined
  // One group per run of steps between other rows, keyed by its first step: call ids are the same live and committed,
  // so the group keeps its node when the turn's user row is committed before it. A reply that splits it, or older rows
  // that join it, give it new nodes; `useTranscriptDisclosures` keeps openness and focus by id across that.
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
// the list in place, so the first resize after a toggle does not follow. When the view does not follow, the focused row
// keeps its place (`anchor`).
function useScrollFollow(hasRows: boolean, list: RefObject<HTMLOListElement | null>, anchor: FocusAnchor) {
  const scroll = useRef<HTMLDivElement>(null)
  const follow = useRef(true)
  const hold = useRef(false)
  const measuredBottom = useRef(0)
  const [showJump, setShowJump] = useState(false)

  useLayoutEffect(() => {
    const box = scroll.current
    if (!box || !list.current) return
    const resize = () => {
      const held = hold.current
      hold.current = false
      // Measure against the old bottom: growth is not a scroll away from the latest reply.
      const pin = follow.current && !held
      if (pin) box.scrollTop = Math.max(0, box.scrollHeight - box.clientHeight)
      anchor.settle(box, !pin)
      const bottom = Math.max(0, box.scrollHeight - box.clientHeight)
      measuredBottom.current = bottom
      follow.current = bottom - box.scrollTop <= followDistance
      setShowJump(!follow.current)
    }
    resize()
    const observer = new ResizeObserver(resize)
    observer.observe(box)
    observer.observe(list.current)
    // A click on a summary (also Enter or Space) is a user toggle: one toggle, one resize.
    const toggle = (event: MouseEvent) => { if ((event.target as Element).closest('summary')) hold.current = true }
    const rows = list.current
    rows.addEventListener('click', toggle, true)
    return () => {
      observer.disconnect()
      rows.removeEventListener('click', toggle, true)
    }
  }, [hasRows, list, anchor])

  function onScroll(event: UIEvent<HTMLDivElement>) {
    const box = event.currentTarget
    const bottom = box.scrollHeight - box.clientHeight
    const previous = Math.min(measuredBottom.current, bottom)
    follow.current = previous - box.scrollTop <= followDistance
    anchor.scrolled(box)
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

  return { scroll, showJump: hasRows && showJump, onScroll, jumpToBottom }
}

export type TranscriptView = {
  messages: Message[]; tools: Tool[]; partial?: { id: string; text: string }; running: boolean; loaded: boolean
}

export function AgentTranscript({ view, sending, readStep }: { view: TranscriptView; sending: boolean; readStep?: ReadStep }) {
  const { messages, tools, partial, running, loaded } = view
  const [cache] = useState<DetailCache>(() => new Map())
  const rows = groupRows(messages, tools)
  const tail = rows.at(-1)
  const thinking = !partial && (running || sending) && tail?.type === 'message'
    && tail.message.role === 'user'
  if (partial) rows.push({ type: 'message', message: { ...partial, role: 'assistant', state: null, tool: null, delivery_id: null } })

  const hasRows = rows.length > 0
  const list = useRef<HTMLOListElement>(null)
  const groups = rows.flatMap((row) => row.type === 'tools' ? [row.tools.map((tool) => tool.call_id)] : [])
  const { disclosures, anchor } = useTranscriptDisclosures(groups, list, hasRows)
  const { scroll, showJump, onScroll, jumpToBottom } = useScrollFollow(hasRows, list, anchor)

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
