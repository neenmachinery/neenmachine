// Queue strip of the main thread: the running turn and the waiting messages of every channel (NM-248 S4W, Q5).
import { useRef } from 'react'
import { Button, focusLanding, Icon, Note, StatusBadge } from '../ui'
import type { QueueItem } from './agentMainApi'
import { useInlineError } from './agentOutage'
import { hostLine } from './hostEvent'
import type { MainThread } from './useMainThread'

const channelLabel = { web: 'web', imessage: 'imessage', host: 'host' } as const
const stateLabel = { running: 'running', dispatching: 'starting', queued: 'queued' } as const
const stateTone = (item: QueueItem) => item.abort_requested ? 'warn' : item.state === 'running' ? 'good' : 'neutral'

// The first candidate that is on the page and visible takes focus.
function land(...candidates: (Element | null | undefined)[]) {
  const target = candidates.find((el): el is HTMLElement => el instanceof HTMLElement && el.isConnected && el.getClientRects().length > 0)
  if (target) focusLanding(target)
}
// After React applies the write's state, so a removed row is gone and the next one is in place.
const afterRender = (run: () => void) => requestAnimationFrame(() => requestAnimationFrame(run))

// A started row shows its state only: the composer's `stop` ends the running turn.
function Row({ item, thread, act }: { item: QueueItem; thread: MainThread; act: (item: QueueItem) => void }) {
  const busy = thread.queueBusy.has(item.event_id)
  const started = item.state !== 'queued'
  const state = started && item.abort_requested ? 'stopping…'
    : `${stateLabel[item.state]}${item.state === 'queued' && item.position ? ` · ${item.position}` : ''}`
  const who = channelLabel[item.channel]
  // A host event's preview is its stored text cut at 120 characters: only its safe line shows.
  const preview = item.channel === 'host' ? hostLine(item.preview) ?? 'host event' : item.preview
  // The row itself takes focus after a write on the row before it: Enter there does nothing, so a second key press cannot act.
  return <li tabIndex={-1} aria-label={`${state} ${who} message: ${preview.slice(0, 80)}`}
    className="flex min-w-0 items-start gap-x-3 px-3 py-2 outline-none odd:bg-stripe focus-visible:focus-indicator focus-visible:-outline-offset-2 max-[700px]:flex-wrap" data-event={item.event_id}>
    <div className="grid min-w-0 flex-1 gap-1">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1 font-mono text-2xs text-muted [&>span:first-child]:leading-(--text-2xs--line-height)!">
        <StatusBadge tone={stateTone(item)}>{state}</StatusBadge>
        <span className="inline-flex items-center gap-1 font-mono text-2xs text-muted [&_.icon]:size-3">
          {item.channel === 'imessage' && <Icon name="agent" />}{who}
        </span>
      </div>
      <p className="m-0 whitespace-pre-wrap font-mono text-xs wrap-anywhere">{preview}</p>
    </div>
    {!started && <Button className="shrink-0" busy={busy} aria-label={`cancel queued ${who} message${item.position ? ` ${item.position}` : ''}`}
      onClick={() => act(item)}>cancel</Button>}
  </li>
}

// `collapsed`: the phone summary row stands for the list; notices and errors still show.
// `hideHeading`: the phone summary row already names the queue counts; omit the duplicate heading.
export function MainQueue({ thread, collapsed, hideHeading, fallback }: { thread: MainThread; collapsed: boolean; hideHeading?: boolean; fallback: () => HTMLElement | null }) {
  const { active, queue, stoppedFromWeb, queueError } = thread
  const errorRole = useInlineError(queueError)
  const waiting = queue.filter((item) => item.event_id !== active?.event_id)
  const section = useRef<HTMLElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  // After the write the row's control is gone or disabled: focus the next row itself (never its control), else the heading.
  async function act(item: QueueItem) {
    const rows = [...(active ? [active] : []), ...waiting]
    const next = rows[rows.findIndex((row) => row.event_id === item.event_id) + 1]?.event_id
    if (!await thread.cancel(item)) return
    afterRender(() => land(next ? section.current?.querySelector(`[data-event="${CSS.escape(next)}"]`) : null, heading.current, fallback()))
  }
  if (collapsed && !queueError && !stoppedFromWeb) return null
  return <section ref={section} className="mx-auto box-border grid w-full max-w-[46rem] flex-none gap-2 px-gutter pt-2" aria-label="queue">
    {/* First, so the phone shows it right below the summary row. */}
    {queueError && <Note tone="danger" className="my-0! max-w-none! text-xs!"><p className="m-0" role={errorRole}>{queueError}</p></Note>}
    {!collapsed && <>
      {/* An idle queue shows nothing; the heading names the queue only while a turn runs or waits. */}
      {!hideHeading && (active || waiting.length > 0) && <h2 ref={heading} tabIndex={-1} className="m-0 flex flex-wrap items-baseline gap-x-2 font-mono text-xs font-normal text-muted outline-none focus-visible:focus-indicator focus-visible:outline-offset-3">
        queue
      </h2>}
      {(active || waiting.length > 0) && <ol className="m-0 grid list-none border border-line-soft p-0" role="list">
        {active && <Row item={active} thread={thread} act={act} />}
        {waiting.map((item) => <Row key={item.event_id} item={item} thread={thread} act={act} />)}
      </ol>}
    </>}
    {stoppedFromWeb && <Note tone="warn" className="my-0! max-w-none! text-xs!">
      <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1.5">
        <p className="m-0" role="status">stopped the imessage turn. no partial reply was sent.</p>
        <Button onClick={() => { thread.dismissStopNotice(); afterRender(() => land(heading.current, fallback())) }}>dismiss</Button>
      </div>
    </Note>}
  </section>
}
