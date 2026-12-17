// The main agent page: one canonical thread, no "new conversation" action (NM-248 S4W, dormant until S4B routes it).
import { useEffect, useId, useRef, useState } from 'react'
import { Button, composing, Glyph, Note, PageHeader, SearchField, StateMessage, StatusBadge } from '../../src/ui'
import { ApprovalCard } from '../../src/pages/AgentApproval'
import type { Tool } from '../../src/pages/agentApi'
import { AgentHistory } from './AgentHistory'
import { type BlockKind, type SearchHit, searchMain, type Warning } from './agentMainApi'
import { MainQueue } from './MainQueue'
import { Transcript } from './Transcript'
import { type MainThread, useMainThread } from './useMainThread'

const resetNote = 'daily limit reached; resets at 00:00 UTC'
const metricLabel = (metric: string) => metric === 'events' ? 'messages' : metric

function status(thread: MainThread): { text: string; tone: 'neutral' | 'warn' | 'bad' | 'good' } {
  const { kind, status: runner, link } = thread
  if (runner.state === 'blocked' && kind === 'transport') return { text: `reconnecting (${runner.cause})`, tone: 'warn' }
  if (runner.state === 'blocked' && kind === 'configuration') return { text: `engine unavailable (${runner.cause})`, tone: 'bad' }
  if (kind === 'limit') return { text: resetNote, tone: 'warn' }
  if (link === 'reconnecting') return { text: 'reconnecting (live updates)', tone: 'warn' }
  if (link === 'connecting') return { text: 'connecting', tone: 'neutral' }
  return { text: 'ready', tone: 'good' }
}

// Warnings of the budget window day and of today, newest percent per metric.
function warningLines(warnings: Warning[]) {
  const top = new Map<string, Warning>()
  for (const row of warnings) if ((top.get(row.metric)?.percent ?? 0) < row.percent) top.set(row.metric, row)
  return [...top.values()].map((row) => `${metricLabel(row.metric)} at ${row.percent}% of the daily limit (${row.day})`)
}

function Blocked({ thread }: { thread: MainThread }) {
  const { kind, status: runner, warnings } = thread
  const lines = warningLines(warnings)
  if (kind === 'ready') return lines.length ? <Note tone="warn" className="my-0! max-w-none! text-[13px]/[20px]!">
    <p className="m-0">{lines.join('; ')}.</p>
  </Note> : null
  const cause = runner.state === 'blocked' ? runner.cause : ''
  const body = kind === 'transport' ? { tone: 'warn' as const, title: `reconnecting (${cause})`,
    detail: 'showing committed messages only. you can still send: a message waits here and retries until the agent takes it.' }
    : kind === 'configuration' ? { tone: 'danger' as const, title: `engine unavailable (${cause})`,
      detail: 'sending is off until the engine configuration is fixed. queued messages stay queued and you can cancel them.' }
    : { tone: 'warn' as const, title: resetNote,
      detail: `sending is off until the reset. queued messages stay queued.${lines.length ? ` ${lines.join('; ')}.` : ''}` }
  return <Note tone={body.tone} className="my-0! max-w-none! text-[13px]/[20px]!">
    <p className="m-0"><strong>{body.title}</strong></p><p className="m-0 mt-0.5">{body.detail}</p>
  </Note>
}

function disabledReason(kind: BlockKind, thread: MainThread) {
  if (kind === 'configuration' && thread.status.state === 'blocked') return `sending is off: engine unavailable (${thread.status.cause}).`
  if (kind === 'limit') return `sending is off: ${resetNote}.`
  if (!thread.conversationId) return 'loading the main thread…'
}

function Composer({ thread }: { thread: MainThread }) {
  const { delivery, kind } = thread
  const field = useId()
  const hint = useId()
  const reason = disabledReason(kind, thread)
  const { outgoing } = delivery
  const blocked = !!reason
  const seconds = outgoing?.retryAt ? Math.max(1, Math.round((outgoing.retryAt - Date.now()) / 1000)) : 0
  return <form className="mx-auto box-border grid w-full max-w-[46rem] flex-none grid-cols-[minmax(0,1fr)] gap-[8px] px-gutter pt-[12px] pb-[max(12px,env(safe-area-inset-bottom))]"
    onSubmit={(event) => { event.preventDefault(); if (!blocked) delivery.send() }}>
    <div className="grid grid-cols-[minmax(0,1fr)] gap-1.5 bg-toolbar px-2.5 py-2.5">
      <label className="sr-only" htmlFor={field}>message to the main agent</label>
      <div className="grid grid-cols-[minmax(0,1fr)_auto] items-end gap-[8px] [&>.button]:w-target-pointer [&>.button]:px-0 pointer-coarse:[&>.button]:w-target-coarse">
        <textarea id={field} data-primitive="" rows={1} maxLength={8000} aria-describedby={hint}
          className="input box-border field-sizing-content w-full min-h-target-pointer max-h-[200px] resize-none overflow-auto rounded-control border-0 bg-transparent p-[8px] font-mono text-[15px]/[24px] focus-visible:outline-none pointer-coarse:min-h-target-coarse [@media(max-width:700px)]:text-[16px]/[24px]"
          placeholder={blocked ? 'sending is off' : 'write a message'} disabled={blocked} readOnly={!!outgoing}
          value={outgoing?.text ?? delivery.text} onChange={(event) => delivery.edit(event.target.value)}
          onKeyDown={(event) => {
            if (event.key !== 'Enter' || event.shiftKey || event.altKey || event.ctrlKey || event.metaKey || composing(event)
              || !window.matchMedia('(pointer: fine)').matches) return
            event.preventDefault()
            event.currentTarget.form?.requestSubmit()
          }} />
        <Button type="submit" className="primary" aria-label="send message" title="send message" busy={!!outgoing && !outgoing.retrying}
          disabled={blocked || !!outgoing || !delivery.text.trim()} failed={!!delivery.error}><Glyph name="up" /></Button>
      </div>
      <div id={hint} className="flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-1 px-2 font-mono text-[12px]/[18px] text-muted" aria-live="polite">
        {outgoing?.retrying ? <><span className="text-orange">sending, retrying (attempt {outgoing.attempt + 1}; next try in {seconds} s)</span>
          <Button onClick={delivery.stopRetrying}>stop retrying</Button></>
          : outgoing ? <span>sending…</span>
          : reason ? <span className="text-danger">{reason}</span>
          : delivery.error ? <span className="text-danger" role="alert">{delivery.error}</span>
          : delivery.notice ? <span>{delivery.notice}</span>
          : <span className="hidden pointer-fine:inline">enter to send, shift+enter for a new line</span>}
      </div>
    </div>
  </form>
}

function Search({ query }: { query: string }) {
  const [result, setResult] = useState<{ q: string; hits?: SearchHit[]; error?: true }>()
  useEffect(() => {
    const ctrl = new AbortController()
    const timer = setTimeout(() => void searchMain(query, ctrl.signal).then((hits) => { if (!ctrl.signal.aborted) setResult({ q: query, hits }) },
      () => { if (!ctrl.signal.aborted) setResult({ q: query, error: true }) }), 250)
    return () => { clearTimeout(timer); ctrl.abort() }
  }, [query])
  const current = result?.q === query ? result : undefined
  return <div className="min-h-0 flex-1 overflow-y-auto" role="region" aria-label="search results" tabIndex={0}>
    {current?.error ? <StateMessage role="alert" message="cannot search the main thread." />
      : !current?.hits ? <StateMessage message="searching…" />
      : !current.hits.length ? <StateMessage message="no matching messages." />
      : <ol className="mx-auto my-0 box-border grid w-full max-w-[46rem] list-none gap-0 p-0 px-gutter py-3">{current.hits.map((hit) =>
        <li key={hit.message_id} className="grid gap-1 px-3 py-2 odd:bg-stripe">
          <span className="font-mono text-[12px]/[18px] text-muted">{hit.role === 'user' ? 'you' : hit.role}</span>
          <p className="m-0 whitespace-pre-wrap font-mono text-[14px]/[22px] wrap-anywhere">{hit.snippet.map(({ text, hit: match }, i) =>
            match ? <mark className="bg-picked text-fg" key={i}>{text}</mark> : text)}</p>
        </li>)}</ol>}
  </div>
}

export function AgentMain() {
  const thread = useMainThread()
  const [history, setHistory] = useState(false)
  const [query, setQuery] = useState('')
  const historyButton = useRef<HTMLButtonElement>(null)
  const returning = useRef(false)
  useEffect(() => {
    if (!history && returning.current) historyButton.current?.focus()
    returning.current = false
  }, [history])
  const { approvals, active } = thread
  const cards = new Map(approvals.pending.map((row) => [row.id, row]))
  for (const row of approvals.settled.values()) cards.set(row.id, row)
  const cardFor = (tool: Tool) => tool.approval_id ? cards.get(tool.approval_id)
    : [...cards.values()].reverse().find((row) => row.call_id === tool.call_id)
  const shown = status(thread)
  const q = query.trim().slice(0, 200)
  const conversation = thread.conversationId
    ? { id: thread.conversationId, title: 'main agent', running: !!active, updated_at: '', archived_at: null } : undefined
  return <main className="agent-main mx-auto box-border flex h-full w-full max-w-data flex-col px-12 pt-6 max-[900px]:px-5 max-[700px]:px-0 max-[700px]:pt-3 max-[700px]:[&_button]:min-h-target-coarse">
    <title>main agent · neenmachine</title>
    <div className="mb-2 shrink-0 max-[700px]:px-gutter">
      <PageHeader title="main agent" description={<span className="inline-flex flex-wrap items-baseline gap-x-2">
        <span className="max-[700px]:hidden">one thread for web and imessage.</span> <StatusBadge tone={shown.tone} role="status" aria-live="polite">{shown.text}</StatusBadge>
      </span>} action={!history && <Button ref={historyButton} onClick={() => setHistory(true)}>legacy history</Button>} />
    </div>
    {history ? <AgentHistory approvals={approvals} onClose={() => { returning.current = true; setHistory(false) }} /> : <>
      <div className="grid shrink-0 gap-2 bg-toolbar px-gutter py-1.5 [&_.search-field]:w-full [&_.search-field]:max-w-[26rem]">
        <SearchField label="search the main thread" placeholder="search the main thread" value={query} onChange={(value) => setQuery(value.slice(0, 200))} />
      </div>
      <div className="grid shrink-0 gap-2 px-gutter pt-2 empty:hidden"><Blocked thread={thread} />{thread.hasOlder && !q &&
        <p className="m-0 font-mono text-[12px]/[18px] text-muted">showing the newest 200 messages. search to find older ones.</p>}</div>
      <div className="grid min-h-0 flex-1 grid-cols-[minmax(0,1fr)] grid-rows-[minmax(0,1fr)_auto_auto] min-[1100px]:grid-cols-[minmax(0,1fr)_minmax(16rem,22rem)] min-[1100px]:grid-rows-[minmax(0,1fr)_auto]">
        <div className="flex min-h-0 min-w-0 flex-col">
          {q ? <Search query={q} /> : thread.loadError && !conversation
            ? <StateMessage role="alert" message={`${thread.loadError} retrying…`} />
            : <Transcript view={{ messages: thread.messages, tools: thread.tools, partial: thread.partial, running: !!active,
              connectionIssue: undefined, conversation }} sending={!!thread.delivery.outgoing} approvals={approvals} cardFor={cardFor} />}
        </div>
        <div className="min-w-0 min-[1100px]:col-start-1 min-[1100px]:row-start-2"><Composer thread={thread} /></div>
        <aside className="grid min-h-0 min-w-0 content-start gap-3 overflow-y-auto pb-3 max-[1099px]:max-h-[28dvh] min-[1100px]:col-start-2 min-[1100px]:row-span-2 min-[1100px]:row-start-1 min-[1100px]:border-s min-[1100px]:border-line-soft min-[1100px]:pt-2" aria-label="queue and approvals">
          <MainQueue thread={thread} />
          <section className="mx-auto box-border grid w-full max-w-[46rem] gap-2 px-gutter" aria-label="pending approvals">
            <h2 className="m-0 font-mono text-[13px]/[20px] font-normal text-muted">approvals <span className="tabular-nums">· {approvals.pending.length} pending</span></h2>
            {approvals.pending.map((approval) => <ApprovalCard key={approval.id} approval={approval} approvals={approvals} />)}
            {approvals.error && <Note tone="danger" className="my-0! max-w-none! text-[13px]/[20px]!"><p className="m-0" role="alert">{approvals.error}</p></Note>}
          </section>
        </aside>
      </div>
    </>}
  </main>
}
