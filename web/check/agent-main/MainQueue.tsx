// Queue strip of the main thread: the running turn and the waiting messages of every channel (NM-248 S4W, Q5).
import { Button, Note, StatusBadge } from '../../src/ui'
import type { QueueItem } from './agentMainApi'
import type { MainThread } from './useMainThread'

const channelLabel = { web: 'web', imessage: 'imessage' } as const

function Row({ item, thread }: { item: QueueItem; thread: MainThread }) {
  const busy = thread.queueBusy.has(item.event_id)
  const started = item.state !== 'queued'
  const stopping = started && item.abort_requested
  const state = item.state === 'running' ? stopping ? 'stopping…' : 'running'
    : item.state === 'dispatching' ? stopping ? 'stopping…' : 'starting' : `queued${item.position ? ` · ${item.position}` : ''}`
  const who = channelLabel[item.channel]
  return <li className="flex min-w-0 items-start gap-x-3 px-3 py-2 odd:bg-stripe max-[700px]:flex-wrap" data-event={item.event_id}>
    <div className="grid min-w-0 flex-1 gap-1">
      <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1 font-mono text-[12px]/[18px] text-muted">
        <StatusBadge tone={item.channel === 'imessage' ? 'warn' : 'neutral'}>{who}</StatusBadge>
        <span className="tabular-nums">{state}</span>
      </div>
      <p className="m-0 line-clamp-2 whitespace-pre-wrap font-mono text-[13px]/[20px] wrap-anywhere">{item.preview}</p>
    </div>
    {/* Separate controls: cancel removes a message before it starts; stop ends the running turn (any channel). */}
    {started ? <Button className="shrink-0" busy={busy} disabled={stopping}
      aria-label={`stop running ${who} turn`} onClick={() => void thread.stop(item)}>{stopping ? 'stopping' : 'stop'}</Button>
      : <Button className="shrink-0" busy={busy} aria-label={`cancel queued ${who} message${item.position ? ` ${item.position}` : ''}`}
        onClick={() => void thread.cancel(item)}>cancel</Button>}
  </li>
}

export function MainQueue({ thread }: { thread: MainThread }) {
  const { active, queue, stoppedFromWeb, queueError } = thread
  const waiting = queue.filter((item) => item.event_id !== active?.event_id)
  return <section className="mx-auto box-border grid w-full max-w-[46rem] flex-none gap-2 px-gutter pt-2" aria-label="queue">
    <h2 className="m-0 flex flex-wrap items-baseline gap-x-2 font-mono text-[13px]/[20px] font-normal text-muted">
      queue <span className="tabular-nums">{active ? 'running 1' : 'idle'} · waiting {waiting.length}</span>
    </h2>
    {(active || waiting.length > 0) && <ol className="m-0 grid max-h-[min(40vh,18rem)] list-none overflow-y-auto border border-line-soft p-0" role="list">
      {active && <Row item={active} thread={thread} />}
      {waiting.map((item) => <Row key={item.event_id} item={item} thread={thread} />)}
    </ol>}
    {stoppedFromWeb && <Note tone="warn" className="my-0! max-w-none! text-[13px]/[20px]!">
      <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1.5">
        <p className="m-0" role="status">stopped the imessage turn. the sender got a “stopped from web” text and no partial reply.</p>
        <Button onClick={thread.dismissStopNotice}>dismiss</Button>
      </div>
    </Note>}
    {queueError && <Note tone="danger" className="my-0! max-w-none! text-[13px]/[20px]!"><p className="m-0" role="alert">{queueError}</p></Note>}
  </section>
}
