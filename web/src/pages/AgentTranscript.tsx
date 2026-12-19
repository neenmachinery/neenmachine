import { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router'
import { Markdown } from '../Markdown'
import { size } from '../size'
import { Glyph, Icon, IconButton, Note, StateMessage } from '../ui'
import { type Attachment, type Message, type Step } from './agentApi'
import { ActivityGroup, detailCache, type Readers } from './AgentSteps'
import { useTranscriptDisclosures } from './useTranscriptDisclosures'
type Row = { type: 'message'; message: Message } | { type: 'steps'; key: string; steps: Step[] }

// A committed step row as a step; other rows are none.
function stepOf(message: Message): Step | undefined {
  if (message.tool) return { kind: 'tool', id: message.id, tool: message.tool }
  if (message.role !== 'reasoning') return
  const fields = message.reasoning
  return { kind: 'reasoning', id: message.id, reasoning: { id: message.id, text: message.text, summary: !!fields?.provider_summary,
    clipped: !!fields?.clipped, live: false } }
}

function groupRows(messages: Message[], live: Step[]) {
  const rows: Row[] = []
  let activity: Extract<Row, { type: 'steps' }> | undefined
  // One group per run of steps between other rows, keyed by its first step: step ids are the same live and committed,
  // so the group keeps its node when the turn's user row is committed before it. A reply that splits it, or older rows
  // that join it, give it new nodes; `useTranscriptDisclosures` keeps openness and focus by id across that.
  const add = (step: Step) => {
    if (!activity) {
      activity = { type: 'steps', key: `step:${step.id}`, steps: [] }
      rows.push(activity)
    }
    activity.steps.push(step)
  }
  for (const message of messages) {
    const step = stepOf(message)
    if (step) add(step)
    else {
      rows.push({ type: 'message', message })
      activity = undefined
    }
  }
  // A live step can outlast the arrival of a later committed step.
  live.forEach(add)
  return rows
}

// Image types every supported browser draws inline; any other file is a link.
const inline = ['image/jpeg', 'image/png', 'image/gif', 'image/webp']

// A file the agent attached to its reply: the artifact inline or as a link.
function AttachedFile({ file }: { file: Attachment }) {
  const id = encodeURIComponent(file.artifact_id)
  return <figure className="m-0 grid justify-items-start gap-[6px]">
    {inline.includes(file.mime) && <Link to={`/artifacts/${id}`} className="block max-w-full">
      <img className="block h-auto max-h-[480px] max-w-full rounded-control" src={`/artifacts/api/files/${id}/raw`} alt={file.name} loading="lazy" />
    </Link>}
    <figcaption className="font-mono text-xs text-muted wrap-anywhere">
      <Link to={`/artifacts/${id}`}>{file.name}</Link> · {size(file.size)}
    </figcaption>
  </figure>
}

// Quiet overlaid copy icon on assistant replies: zero layout height on desktop and touch alike.
function MessageCopy({ source }: { source: string }) {
  const [status, setStatus] = useState('')
  const timer = useRef<ReturnType<typeof setTimeout>>(undefined)
  useEffect(() => () => clearTimeout(timer.current), [])
  async function copy() {
    clearTimeout(timer.current)
    setStatus('')
    try {
      await navigator.clipboard.writeText(source)
      setStatus('Copied')
    } catch {
      setStatus('Could not copy. Select the text and copy it.')
    }
    timer.current = setTimeout(() => setStatus(''), 2500)
  }
  const copied = status === 'Copied'
  return <div className="agent-copy absolute top-0 end-0 z-1 inline-flex items-center gap-1 [@media(hover:hover)_and_(pointer:fine)]:not-has-[.agent-copy-status:not(:empty)]:opacity-0 [@media(hover:hover)_and_(pointer:fine)]:group-hover:opacity-100 [@media(hover:hover)_and_(pointer:fine)]:group-focus-within:opacity-100 motion-safe:[@media(hover:hover)_and_(pointer:fine)]:transition-opacity motion-safe:[@media(hover:hover)_and_(pointer:fine)]:duration-120 motion-safe:[@media(hover:hover)_and_(pointer:fine)]:ease-out group-focus-within:duration-0">
    {status && !copied && <span className="bg-toolbar px-1.5 py-0.5 font-mono text-2xs text-danger">{status}</span>}
    <IconButton className="bg-canvas! max-[700px]:size-target-coarse!" aria-label="Copy message" title={copied ? 'Copied' : 'Copy message'} onClick={() => void copy()}>
      <Glyph name={copied ? 'done' : 'series'} />
    </IconButton>
    <span className="agent-copy-status sr-only" role="status">{status}</span>
  </div>
}

export type TranscriptView = {
  messages: Message[]; live: Step[]; partial?: { id: string; text: string }; running: boolean; loaded: boolean
}

export function AgentTranscript({ view, sending, read }: { view: TranscriptView; sending: boolean; read?: Readers }) {
  const { messages, live, partial, running, loaded } = view
  const [cache] = useState(detailCache)
  const rows = groupRows(messages, live)
  const tail = rows.at(-1)
  // Until the turn shows reasoning, a step, or reply text.
  const thinking = !partial && (running || sending) && tail?.type === 'message'
    && tail.message.role === 'user'
  // The block that streams now: live reasoning that is the running turn's latest row.
  const last = tail?.type === 'steps' ? tail.steps.at(-1) : undefined
  const streaming = running && !partial && last?.kind === 'reasoning' && last.reasoning.live ? last.id : undefined
  if (partial) rows.push({ type: 'message', message: { ...partial, role: 'assistant', state: null, tool: null, delivery_id: null } })

  const hasRows = rows.length > 0
  const groups = rows.flatMap((row) => row.type === 'steps' ? [row.steps.map((step) => step.id)] : [])
  // New rows, reply text, or streamed reasoning (and each reply's parsed body, `rendered`): the only changes in the list
  // that may pin the view. A key, not a sum: a commit that adds rows and removes live ones always changes it.
  const streamed = live.reduce((sum, step) => sum + (step.kind === 'reasoning' ? step.reasoning.text.length : 0), 0)
  const content = [messages.length, messages.at(-1)?.id, live.length, live.at(-1)?.id, streamed, partial?.id,
    partial?.text.length, thinking].join(':')
  const { disclosures, list, scroll, showJump, onScroll, jumpToBottom, rendered } = useTranscriptDisclosures(groups, content, live.length > 0, hasRows)

  return <div className="relative flex min-h-0 flex-1"><div className="agent-history relative flex min-h-0 flex-1 flex-col overflow-auto overscroll-contain [overflow-anchor:none] [scrollbar-gutter:stable] focus-visible:-outline-offset-[8px]" ref={scroll} role="region" aria-label="message history" tabIndex={0}
    onScroll={onScroll}>
    {hasRows ? <ol className="mx-auto my-0 box-border flex w-full max-w-[46rem] flex-none list-none flex-col gap-[26px] px-gutter pt-[28px] pb-[44px] [.agent-dock_&]:gap-[18px] [.agent-dock_&]:pt-[18px] [.agent-dock_&]:pb-[28px] [@media(max-width:700px)]:gap-[20px] [@media(max-width:700px)]:pt-[18px] [@media(max-width:700px)]:pb-[28px]" role="list" ref={list}>
      {rows.map((row) => {
        if (row.type === 'steps') return <ActivityGroup key={row.key} steps={row.steps} streaming={streaming} read={read} cache={cache} disclosures={disclosures} />
        const { message } = row
        // state 'sent': the agent texted it to the operator with message().
        const texted = message.state === 'sent' && <span className="inline-flex items-center gap-1 font-mono text-2xs text-muted [&_.icon]:size-3" aria-hidden="true"><Icon name="agent" />imessage</span>
        if (message.role === 'assistant' && message.attachment) return <li className="agent-assistant grid min-w-0 gap-[4px]" key={message.id} data-row={message.id}>
          <span className="sr-only">{texted ? 'Assistant attached via imessage' : 'Assistant attached'}</span>
          {texted}
          <AttachedFile file={message.attachment} />
        </li>
        if (message.role === 'assistant') {
          const streaming = message.id === partial?.id
          return <li className="agent-assistant group relative box-border w-full min-w-0 [&>.markdown]:leading-(--text-base--line-height)! pointer-coarse:min-h-target-coarse pointer-coarse:pe-12 [@media(not_(hover:hover))]:min-h-target-coarse [@media(not_(hover:hover))]:pe-12" key={message.id} data-row={message.id}>
            <span className="sr-only">{texted ? 'Assistant via imessage' : 'Assistant'}</span>
            {texted && <div className="mb-0.5 flex items-center gap-2">{texted}</div>}
            <Markdown text={message.text} agent streaming={streaming} onRender={rendered} />
            {!streaming && message.text && <MessageCopy source={message.text} />}
          </li>
        }
        if (message.role === 'notice') return <li className="agent-notice min-w-0" key={message.id} data-row={message.id}>
          <Note tone="warn" label="notice" className="my-0! w-full max-w-none! leading-(--text-base--line-height)! [&>:first-child]:text-xs! [&>:first-child]:tracking-normal! [&>:first-child]:normal-case!"><p className="whitespace-pre-wrap">{message.text}</p></Note>
        </li>
        return <li className="agent-user grid min-w-0 max-w-[min(82%,38rem)] justify-items-end gap-[4px] self-end wrap-anywhere" key={message.id} data-row={message.id}>
          <span className="sr-only">You</span>
          {message.context && <span className="m-0 inline-flex items-center gap-1 font-mono text-2xs text-muted">{message.context.label}</span>}
          {message.text && <p className="agent-user-text m-0 whitespace-pre-wrap bg-selected px-4 py-2.5 font-mono text-base wrap-anywhere">{message.text}</p>}
        </li>
      })}
      {thinking && <li className="-mt-[14px] min-w-0 font-mono text-xs text-muted [&>div]:flex [&>div]:min-h-[30px] [&>div]:items-center [&>div]:gap-[6px]"><div role="status"><span className="agent-spinner size-[13px] flex-none rounded-[50%] border border-(--color-line-control) border-t-fg motion-safe:animate-spin motion-safe:[animation-duration:750ms] motion-reduce:border-fg" aria-hidden="true" />thinking…</div></li>}
    </ol> : !loaded && <div className="mx-auto box-border w-full max-w-[46rem] [&_.page-state]:max-w-none [&_.page-state_p]:leading-(--text-base--line-height)!"><StateMessage message="loading…" /></div>}
  </div>{showJump && <IconButton className="absolute start-1/2 bottom-[8px] z-1 -translate-x-1/2 bg-toolbar! [&>.glyph]:rotate-180" aria-label="Jump to bottom" title="Jump to bottom" onClick={jumpToBottom}><Glyph name="up" /></IconButton>}</div>
}
