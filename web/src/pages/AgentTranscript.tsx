import { useEffect, useState } from 'react'
import { Link } from 'react-router'
import { Markdown } from '../Markdown'
import { notice } from '../notice'
import { size } from '../size'
import { Glyph, IconButton, Note, StateMessage } from '../ui'
import { copiedStatus, useCopy } from '../useCopy'
import { type Attachment, type Message, type Step } from './agentApi'
import { AgentDetails } from './AgentDetails'
import { hostEvent, hostLine } from './hostEvent'
import { detailCache, type Readers, TurnDetails } from './AgentSteps'
import { useTranscriptDisclosures } from './useTranscriptDisclosures'
// A turn: the operator's message (or host event), what the agent did, and its replies. Its one details row ends it.
// `user` is its first input; `ended` is set by a notice, after which a new input starts a new turn.
type Turn = { type: 'turn'; key: string; user?: Message; steps: Step[]; replies: Message[]; ended?: boolean }
type Row = { type: 'message'; message: Message } | Turn

// A committed step row as a step; other rows are none.
function stepOf(message: Message): Step | undefined {
  if (message.tool) return { kind: 'tool', id: message.id, tool: message.tool }
  if (message.role !== 'reasoning') return
  const fields = message.reasoning
  return { kind: 'reasoning', id: message.id, reasoning: { id: message.id, text: message.text, summary: !!fields?.provider_summary,
    clipped: !!fields?.clipped, live: false } }
}

// Message rows, each turn's steps folded into the turn's details row after its last message. A turn is keyed by its
// operator message, else (the window starts inside a turn, or its message is not committed yet) by its first step. Its
// members are its step ids, then its key: `useTranscriptDisclosures` keeps openness and focus by members and finds a
// group by its first one, so a turn keeps both when older rows load or its live steps commit with its message. The live
// reply streams above its turn's details.
function groupRows(messages: Message[], live: Step[], partial?: Message) {
  const rows: Row[] = []
  let turn: Turn = { type: 'turn', key: '', steps: [], replies: [] }
  const end = () => { if (turn.user || turn.steps.length) rows.push(turn) }
  for (const message of messages) {
    const step = stepOf(message)
    if (step) {
      turn.key ||= `turn:${step.id}`
      turn.steps.push(step)
      continue
    }
    if (message.role === 'user') {
      // A run of inputs with nothing between them is one turn: the server projects a joined or steered text right after
      // its head, and no committed field tells it apart from a turn that did nothing, so the run shares one details row.
      if (!turn.user || turn.steps.length || turn.replies.length || turn.ended) {
        end()
        turn = { type: 'turn', key: `turn:${message.id}`, user: message, steps: [], replies: [] }
      }
    } else if (message.role === 'assistant') turn.replies.push(message)
    else if (message.role === 'notice') turn.ended = true
    rows.push({ type: 'message', message })
  }
  // Live steps belong to the running turn: the last one, unless it already ended with a reply or notice (the running
  // turn's message commits with its steps at the end). A live step can outlast the arrival of a later committed step.
  const tail = messages.at(-1)
  if (live.length && (tail?.role === 'assistant' || tail?.role === 'notice')) {
    end()
    turn = { type: 'turn', key: '', steps: [], replies: [] }
  }
  for (const step of live) {
    turn.key ||= `turn:${step.id}`
    turn.steps.push(step)
  }
  if (partial) rows.push({ type: 'message', message: partial })
  end()
  return { rows, last: turn }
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

// Quiet copy icon over the reply's end padding: it takes no vertical space. A 28 px box with a 40/44 px hit area that
// grows toward the text, never past the column's end (under the scrollbar).
// Hover devices show it on row hover or keyboard focus; touch shows it always, muted. A failed copy surfaces only via
// the app toast (never covering reply text, announced once); the row live region keeps only the Copied confirmation.
function MessageCopy({ source }: { source: string }) {
  const { status, copy } = useCopy(source)
  const copied = status === copiedStatus
  const failed = !!status && !copied
  useEffect(() => {
    if (failed) notice.error(status, { id: 'agent-copy-failed' })
  }, [failed, status])
  return <div className={`agent-copy absolute -top-[3px] end-0 z-1 flex items-center gap-1 ${failed ? '' : '[@media(hover:hover)_and_(pointer:fine)]:opacity-0'} group-hover:opacity-100 group-focus-within:opacity-100 motion-safe:transition-opacity motion-safe:duration-120 motion-safe:ease-out`}>
    <IconButton className="relative size-7! min-h-0! min-w-0! bg-canvas! before:absolute before:-inset-y-[7px] before:-start-[13px] before:-end-px before:content-[''] pointer-coarse:before:-inset-y-[9px] pointer-coarse:before:-start-[17px]" aria-label="Copy message" title={copied ? 'Copied' : 'Copy message'} failed={failed} onClick={() => void copy()}>
      <Glyph name={copied ? 'done' : 'series'} />
    </IconButton>
    <span className="agent-copy-status sr-only" role="status">{copied ? status : ''}</span>
  </div>
}

// A column in a scroller with a stable scrollbar gutter, inside an `@container` as wide as the composer's column: it
// takes the composer's width and left edge from the container (centered, at most 46rem), and 100cqw - 100% (the gutter,
// whatever the engine draws; none for overlay scrollbars) comes off its width and end padding. So its text edges match
// the composer's at every width, and it never reaches under the scrollbar.
export const scrollColumn = 'box-border w-[calc(min(46rem,100cqw)_-_(100cqw_-_100%))] ms-[max(0px,calc((100cqw_-_46rem)_/_2))] ps-gutter pe-[calc(var(--spacing-gutter)_-_(100cqw_-_100%))]'

export type TranscriptView = {
  messages: Message[]; live: Step[]; partial?: { id: string; text: string }; running: boolean; loaded: boolean
}

export function AgentTranscript({ view, sending, read }: { view: TranscriptView; sending: boolean; read?: Readers }) {
  const { messages, live, partial, running, loaded } = view
  const [cache] = useState(detailCache)
  const { rows, last } = groupRows(messages, live, partial && { ...partial, role: 'assistant', state: null, tool: null, delivery_id: null })
  const busy = running || sending
  const tail = messages.at(-1)
  // Until the turn shows reasoning, a step, or reply text. Its details row waits until then.
  const thinking = !partial && busy && !live.length && tail?.role === 'user'
  const pending = thinking ? last : undefined
  // The block that streams now: live reasoning that is the running turn's latest step.
  const latest = live.at(-1)
  const streaming = running && !partial && latest?.kind === 'reasoning' && latest.reasoning.live ? latest.id : undefined

  const hasRows = rows.length > 0
  const members = (turn: Turn) => [...turn.steps.map((step) => step.id), turn.key]
  const groups = rows.flatMap((row) => row.type === 'turn' ? [members(row)] : [])
  // New rows, reply text, or streamed reasoning (and each reply's parsed body, `rendered`): the only changes in the list
  // that may pin the view. A key, not a sum: a commit that adds rows and removes live ones always changes it.
  const streamed = live.reduce((sum, step) => sum + (step.kind === 'reasoning' ? step.reasoning.text.length : 0), 0)
  const content = [messages.length, messages.at(-1)?.id, live.length, live.at(-1)?.id, streamed, partial?.id,
    partial?.text.length, thinking].join(':')
  const { disclosures, list, scroll, showJump, onScroll, jumpToBottom, rendered } = useTranscriptDisclosures(groups, content, live.length > 0, hasRows)

  return <div className="@container relative flex min-h-0 flex-1 flex-col"><div className="agent-history relative flex min-h-0 flex-1 flex-col overflow-auto overscroll-contain [overflow-anchor:none] [scrollbar-gutter:stable] focus-visible:-outline-offset-[8px]" ref={scroll} role="region" aria-label="message history" tabIndex={0}
    onScroll={onScroll}>
    {hasRows ? <ol className={`${scrollColumn} my-0 flex flex-none list-none flex-col gap-[26px] pt-[28px] pb-[44px] [.agent-dock_&]:gap-[18px] [.agent-dock_&]:pt-[18px] [.agent-dock_&]:pb-[28px] [@media(max-width:700px)]:gap-[20px] [@media(max-width:700px)]:pt-[18px] [@media(max-width:700px)]:pb-[28px]`} role="list" ref={list}>
      {rows.map((row) => {
        // Keyed by its first member, as its disclosure is found: a live step that commits into its turn keeps its nodes.
        if (row.type === 'turn') return row === pending ? null : <TurnDetails key={members(row)[0]} members={members(row)} steps={row.steps}
          facts={{ at: row.user?.created_at, host: !!row.user && hostLine(row.user.text) !== null, replies: row.replies }}
          live={row === last && busy} streaming={streaming} read={read} cache={cache} disclosures={disclosures} />
        const { message } = row
        if (message.role === 'assistant' && message.attachment) return <li className="agent-assistant grid min-w-0 gap-[4px]" key={message.id} data-row={message.id}>
          <span className="sr-only">Assistant attached</span>
          <AttachedFile file={message.attachment} />
        </li>
        if (message.role === 'assistant') {
          const streaming = message.id === partial?.id
          return <li className="agent-assistant group w-full min-w-0" key={message.id} data-row={message.id}>
            <span className="sr-only">Assistant</span>
            <div className="relative box-border w-full min-w-0 pe-9 [&>.markdown]:leading-(--text-base--line-height)!">
              <Markdown text={message.text} agent streaming={streaming} onRender={rendered} />
              {!streaming && message.text && <MessageCopy source={message.text} />}
            </div>
          </li>
        }
        if (message.role === 'notice') return <li className="agent-notice min-w-0" key={message.id} data-row={message.id}>
          <Note tone="warn" label="notice" className="my-0! w-full max-w-none! leading-(--text-base--line-height)! [&>:first-child]:text-xs! [&>:first-child]:tracking-normal! [&>:first-child]:normal-case!"><p className="whitespace-pre-wrap">{message.text}</p></Note>
        </li>
        const host = message.role === 'user' ? hostEvent(message.text) : null
        if (host) return <li className="agent-host min-w-0" key={message.id} data-row={message.id}>
          <AgentDetails label={<span className="wrap-anywhere">{host.line}</span>}>
            <pre className="m-0 max-h-[24rem] overflow-auto whitespace-pre-wrap bg-stripe p-2 font-mono text-xs/[18px] text-fg wrap-anywhere">{host.payload}</pre>
          </AgentDetails>
        </li>
        return <li className="agent-user grid min-w-0 max-w-[min(82%,38rem)] justify-items-end gap-[4px] self-end wrap-anywhere" key={message.id} data-row={message.id}>
          <span className="sr-only">You</span>
          {message.context && <span className="m-0 inline-flex items-center gap-1 font-mono text-2xs text-muted">context: {message.context.label}</span>}
          {message.text && <p className="agent-user-text m-0 whitespace-pre-wrap bg-selected px-4 py-2.5 font-mono text-base wrap-anywhere">{message.text}</p>}
        </li>
      })}
      {thinking && <li className="-mt-[14px] min-w-0 font-mono text-xs text-muted [&>div]:flex [&>div]:min-h-[30px] [&>div]:items-center [&>div]:gap-[6px]"><div role="status"><span className="agent-spinner size-[13px] flex-none rounded-[50%] border border-(--color-line-control) border-t-fg motion-safe:animate-spin motion-safe:[animation-duration:750ms] motion-reduce:border-fg" aria-hidden="true" />thinking…</div></li>}
    </ol> : !loaded && <div className="mx-auto box-border w-full max-w-[46rem] [&_.page-state]:max-w-none [&_.page-state_p]:leading-(--text-base--line-height)!"><StateMessage message="loading…" /></div>}
  </div>{showJump && <div className="flex shrink-0 justify-center pt-[4px] pb-[8px]"><IconButton className="bg-toolbar! [&>.glyph]:rotate-180" aria-label="Jump to bottom" title="Jump to bottom" onClick={jumpToBottom}><Glyph name="up" /></IconButton></div>}</div>
}
