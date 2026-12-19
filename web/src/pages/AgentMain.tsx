import { type KeyboardEvent, type RefObject, useEffect, useId, useRef, useState, useSyncExternalStore } from 'react'
import { buttonStyle, Button, composing, Glyph, IconButton, Menu, Note, PageHeader, SearchField, StateMessage, StatusBadge, useDesktop } from '../ui'
import { Link, useNavigate } from 'react-router'
import type { ReactNode } from 'react'
import { useAgentPageContext } from '../AgentContextRef'
import { useUrlParams } from '../urlParams'
import { AgentAccounts } from './AgentAccounts'
import { AgentHistory } from './AgentHistory'
import { AgentTools } from './AgentTools'
import { AgentMemory } from './AgentMemory'
import { AgentRequests } from './AgentRequests'
import { AgentWatchers } from './AgentWatchers'
import { type BlockKind, limitReached, readReasoning, readStep, type SearchHit, searchMain, type Warning } from './agentMainApi'
import { MainQueue } from './MainQueue'
import { AgentTranscript } from './AgentTranscript'
import { useResidentThread } from './MainThreadOwner'
import { type MainThread } from './useMainThread'

// Step details and full reasoning, read when a row opens.
const readers = { step: readStep, reasoning: readReasoning }
const metricLabel = (metric: string) => metric === 'events' ? 'messages' : metric
const cause = ({ status }: MainThread) => status.state === 'blocked' ? status.cause : ''
const resetNote = (thread: MainThread) => `${limitReached(cause(thread))}; resets at 00:00 UTC`

function status(thread: MainThread): { text: string; tone: 'neutral' | 'warn' | 'bad' | 'good' } {
  const { kind, link } = thread
  // Before the first snapshot nothing below is known: say what is loading or what failed.
  if (!thread.conversationId) return thread.loadError ? { text: 'cannot load the thread; retrying', tone: 'bad' } : { text: 'loading', tone: 'neutral' }
  if (kind === 'transport') return { text: `reconnecting (${cause(thread)})`, tone: 'warn' }
  if (kind === 'configuration') return { text: `engine unavailable (${cause(thread)})`, tone: 'bad' }
  if (kind === 'limit') return { text: resetNote(thread), tone: 'warn' }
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

// What a block means for the reader. A limit block shows no lower warnings: the limit is already reached.
function blockDetail(kind: BlockKind) {
  return kind === 'transport' ? 'showing committed messages only. you can still send: a message waits here and retries until the agent takes it.'
    : kind === 'configuration' ? 'sending is off until the engine configuration is fixed. queued messages stay queued and you can cancel them.'
    : 'sending is off until the reset. queued messages stay queued.'
}

// Desktop: the block as a note. The phone shows the block once, in the composer's hint (see Composer).
function Blocked({ thread, desktop }: { thread: MainThread; desktop: boolean }) {
  const { kind, warnings } = thread
  if (kind === 'ready') {
    const lines = warningLines(warnings)
    return lines.length ? <Note tone="warn" className="my-0! max-w-none! text-xs!"><p className="m-0">{lines.join('; ')}.</p></Note> : null
  }
  // One source for the split (`useDesktop`): exactly one of this note and the composer's phone disclosure shows.
  if (!desktop) return null
  return <Note tone={blockTone(kind)} className="my-0! max-w-none! text-xs!">
    <p className="m-0">{blockDetail(kind)}</p>
  </Note>
}

// Danger only for a configuration block; transport and limit blocks are warnings everywhere.
const blockTone = (kind: BlockKind) => kind === 'configuration' ? 'danger' : 'warn'
const toneText = { danger: 'text-danger', warn: 'text-orange' } as const

function disabledReason(kind: BlockKind, thread: MainThread) {
  if (kind === 'configuration') return `sending is off: engine unavailable (${cause(thread)}).`
  if (kind === 'limit') return `sending is off: ${resetNote(thread)}.`
}

function Composer({ thread, field, compact }: { thread: MainThread; field: RefObject<HTMLTextAreaElement | null>; compact: boolean }) {
  const { delivery, kind } = thread
  const id = useId()
  const hint = useId()
  const desktop = useDesktop() && !compact
  const loading = !thread.conversationId
  const reason = disabledReason(kind, thread)
  const { outgoing } = delivery
  const { context, removeContext } = useAgentPageContext()
  const blocked = loading || !!reason
  // The live region holds only this text; the error alert and the stop control sit beside it.
  const line = outgoing?.retrying ? <span className="text-orange">sending, retrying (attempt {outgoing.attempt + 1})</span>
    : outgoing ? 'sending…'
    : loading ? (thread.loadError ? 'sending is off until the thread loads.' : 'loading the main thread…')
    : reason ? desktop ? <span className={toneText[blockTone(kind)]}>{reason}</span> : undefined
    : delivery.error ? undefined
    : delivery.notice ? delivery.notice
    : <span className="hidden pointer-fine:inline">enter to send, shift+enter for a new line</span>
  return <form className="mx-auto box-border grid w-full max-w-[46rem] flex-none grid-cols-[minmax(0,1fr)] gap-[8px] px-gutter pt-[12px] pb-[max(12px,env(safe-area-inset-bottom))]"
    onSubmit={(event) => { event.preventDefault(); if (blocked) return; delivery.send(context && { kind: context.kind, id: context.id }); field.current?.focus() }}>
    <div className={`grid grid-cols-[minmax(0,1fr)] gap-1.5 bg-toolbar px-2.5 py-2.5 ${kind === 'ready' ? '' : 'max-[700px]:py-2'}`}>
      {context && <Button className="ghost justify-self-start" onClick={removeContext} aria-label={`remove context: ${context.label}`}>context: {context.label} <Glyph name="close" /></Button>}
      <label className="sr-only" htmlFor={id}>message to the main agent</label>
      <div className="grid grid-cols-[minmax(0,1fr)_auto] items-end gap-[8px] [&>.button]:w-target-pointer [&>.button]:px-0 pointer-coarse:[&>.button]:w-target-coarse">
        {/* Blocked: read-only, not disabled, so a kept draft can still be selected and copied. */}
        <textarea id={id} ref={field} data-primitive="" rows={1} maxLength={8000} aria-describedby={hint} aria-disabled={blocked || undefined}
          className="input box-border field-sizing-content w-full min-h-target-pointer max-h-[200px] resize-none overflow-auto rounded-control border-0 bg-transparent p-[8px] font-mono text-base focus-visible:outline-none aria-disabled:text-muted pointer-coarse:min-h-target-coarse [@media(max-width:700px)]:text-input-touch"
          placeholder={blocked ? 'sending is off' : 'write a message'} readOnly={blocked || !!outgoing}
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
      <div id={hint} className="flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-1 px-2 font-mono text-2xs text-muted empty:hidden">
        {line !== undefined && <span className="min-w-0 wrap-anywhere" aria-live="polite">{line}</span>}
        {!outgoing && delivery.error && <span className="min-w-0 text-danger wrap-anywhere" role="alert">{delivery.error}</span>}
        {/* The phone shows a block once, here, with its meaning one tap away. */}
        {!desktop && kind !== 'ready' && !loading && !outgoing && <details className="group min-w-0 basis-full">
          <summary className={`flex min-h-target-coarse cursor-pointer list-none items-center gap-2 outline-none focus-visible:focus-indicator [&::-webkit-details-marker]:hidden ${toneText[blockTone(kind)]}`}>
            <span className="min-w-0 flex-1 wrap-anywhere">{reason ?? `${status(thread).text}: you can still send.`}</span>
            <span className="shrink-0 text-muted group-open:hidden">more</span><span className="hidden shrink-0 text-muted group-open:inline">less</span>
          </summary>
          <p className="m-0 pb-1 wrap-anywhere">{blockDetail(kind)}</p>
        </details>}
        {outgoing?.retryAt && <Button onClick={() => { delivery.stopRetrying(); field.current?.focus() }}>stop retrying</Button>}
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
          <span className="font-mono text-2xs text-muted">{hit.role === 'user' ? 'you' : hit.role}</span>
          <p className="m-0 whitespace-pre-wrap font-mono text-sm/[20px] wrap-anywhere">{hit.snippet.map(({ text, hit: match }, i) =>
            match ? <mark className="bg-picked text-fg" key={i}>{text}</mark> : text)}</p>
        </li>)}</ol>}
  </div>
}

// A held Enter or Space repeats its keydown; on a queue control each repeat would act on whatever has focus
// next. Only a fresh key press acts there.
function ignoreHeldKeys(event: KeyboardEvent) {
  if (event.repeat && (event.key === 'Enter' || event.key === ' ') && event.target instanceof HTMLButtonElement
    && event.target.closest('[data-event]')) event.preventDefault()
}

// The panels that replace the thread under the header, in header order. A wide header shows each as a link; a
// narrower one folds them into one menu so the title keeps its line.
type Panel = 'requests' | 'watchers' | 'memory' | 'tools' | 'history'
const panels: { panel: Panel; label: string }[] = [
  { panel: 'requests', label: 'requests' }, { panel: 'watchers', label: 'watchers' }, { panel: 'memory', label: 'memory' },
  { panel: 'tools', label: 'tools' }, { panel: 'history', label: 'legacy history' }]
// Wide enough for the title and subtitle with its ready badge on one line beside five panel links (requests,
// watchers, memory, tools, legacy history) and a signed-in account usage pill.
const linksQuery = () => window.matchMedia('(min-width: 1240px)')
const onLinksChange = (change: () => void) => {
  const query = linksQuery()
  query.addEventListener('change', change)
  return () => query.removeEventListener('change', change)
}
const panelLink = `button ${buttonStyle} h-target-pointer min-h-target-pointer pointer-coarse:h-target-coarse pointer-coarse:min-h-target-coarse`

export function Component() {
  return <AgentMain />
}

export function AgentMain({ dockControls, fieldRef }: { dockControls?: ReactNode; fieldRef?: RefObject<HTMLTextAreaElement | null> }) {
  const thread = useResidentThread()
  const compact = !!dockControls
  const desktop = useDesktop() && !compact
  const panelLinks = useSyncExternalStore(onLinksChange, () => linksQuery().matches) && desktop
  const params = useUrlParams()
  const navigate = useNavigate()
  // `?history` wins over `?memory`, then `?watchers`, then `?tools`, then `?requests`.
  const panel: Panel | null = compact ? null : (['history', 'memory', 'watchers', 'tools', 'requests'] as const).find((name) => params.has(name)) ?? null
  const [query, setQuery] = useState('')
  const [expanded, setExpanded] = useState(false)
  const openers = useRef(new Map<Panel, HTMLAnchorElement>())
  const panelMenu = useRef<HTMLButtonElement>(null)
  const ownField = useRef<HTMLTextAreaElement>(null)
  const field = fieldRef ?? ownField
  const summary = useRef<HTMLElement | null>(null)
  const summaryRef = (el: HTMLElement | null) => { summary.current = el }
  // Closing a panel (its back button or browser Back) returns focus to what opened it: its link, or the menu.
  const shownPanel = useRef(panel)
  useEffect(() => {
    if (!panel && shownPanel.current) (panelLinks ? openers.current.get(shownPanel.current) : panelMenu.current)?.focus()
    shownPanel.current = panel
  }, [panel, panelLinks])
  const close = () => navigate('/agent', { replace: true })
  const { active, queue } = thread
  const shown = status(thread)
  // The phone header names the block without its cause or reset: the composer line right below says those once.
  const badge = desktop || thread.kind === 'ready' ? shown.text : shown.text.replace(/ \(.*\)$|; resets.*$/, '')
  const q = query.trim().slice(0, 200)
  const conversation = !!thread.conversationId
  const empty = conversation && !thread.messages.length && !thread.live.length && !thread.partial
  // The phone folds the queue into one summary row.
  const waiting = queue.filter((item) => item.event_id !== active?.event_id).length
  // Nothing to expand: the summary is plain text, not a toggle.
  const idle = !!thread.conversationId && !active && !waiting
  const collapsed = !desktop && (!expanded || idle)
  const counts = `${active ? 'running 1' : 'idle'} · waiting ${waiting}`
  const Surface = compact ? 'section' : 'main'
  return <Surface onKeyDownCapture={ignoreHeldKeys} className={`agent-main mx-auto box-border flex min-h-0 h-full w-full max-w-data flex-col ${compact ? '' : 'px-12 pt-6 max-[900px]:px-5 max-[700px]:px-0 max-[700px]:pt-3 max-[700px]:[&_button]:min-h-target-coarse'}`}>
    {compact ? <header className="flex min-w-0 items-center gap-2 bg-toolbar px-gutter">
      <strong className="me-auto">main agent</strong><StatusBadge tone={shown.tone}>{badge}</StatusBadge>{dockControls}
    </header> : panel === 'memory' ? null : <><title>main agent · neenmachine</title>
    <div className="mb-2 shrink-0 max-[700px]:px-gutter">
      <PageHeader title="main agent" description={<span className="inline-flex flex-wrap items-baseline gap-x-2">
        <span className="max-[700px]:hidden">one thread for web and imessage.</span> <StatusBadge tone={shown.tone} role="status" aria-live="polite">{badge}</StatusBadge>
      </span>} action={!panel && <div className="flex flex-wrap items-center gap-1">
        <AgentAccounts thread={thread} />
        {panelLinks ? panels.map(({ panel, label }) => <Link key={panel} to={`/agent?${panel}`} className={panelLink}
          ref={(el) => { if (el) openers.current.set(panel, el); else openers.current.delete(panel) }}>{label}</Link>)
          : <Menu label="agent panels" trigger={<IconButton ref={panelMenu} aria-label="agent panels" title="agent panels"><Glyph name="more" /></IconButton>}>
            {panels.map(({ panel, label }) => <button key={panel} type="button" onClick={() => navigate(`/agent?${panel}`)}>{label}</button>)}
          </Menu>}
      </div>} />
    </div></>}
    {panel === 'history' ? <AgentHistory onClose={close} /> : panel === 'memory' ? <AgentMemory onClose={close} />
      : panel === 'watchers' ? <AgentWatchers onClose={close} /> : panel === 'tools' ? <AgentTools onClose={close} /> : panel === 'requests' ? <AgentRequests onClose={close} /> : <>
      {!compact && <div className="grid shrink-0 gap-2 bg-toolbar px-gutter py-1.5 [&_.search-field]:w-full [&_.search-field]:max-w-[26rem]">
        <SearchField label="search the main thread" placeholder="search the main thread" value={query} onChange={(value) => setQuery(value.slice(0, 200))} />
      </div>}
      <div className="grid shrink-0 gap-2 px-gutter pt-2 pb-2 empty:hidden"><Blocked thread={thread} desktop={desktop} />{thread.hasOlder && !q && desktop &&
        <p className="m-0 font-mono text-2xs text-muted">showing the newest 200 messages. search to find older ones.</p>}</div>
      <div className="grid min-h-0 flex-1 grid-cols-[minmax(0,1fr)] grid-rows-[minmax(0,1fr)_auto_auto] [main_&]:min-[1100px]:grid-cols-[minmax(0,1fr)_minmax(16rem,22rem)] [main_&]:min-[1100px]:grid-rows-[minmax(0,1fr)_auto]">
        <div className="flex min-h-0 min-w-0 flex-col">
          {q ? <Search query={q} /> : thread.loadError && !conversation
            ? <StateMessage role="alert" message={`${thread.loadError} retrying…`} />
            : empty ? <StateMessage message="no messages yet. write below or text the agent." />
            : <AgentTranscript view={{ messages: thread.messages, live: thread.live, partial: thread.partial, running: !!active,
              loaded: conversation }} sending={!!thread.delivery.outgoing} read={readers} />}
        </div>
        <div className="min-w-0 [main_&]:min-[1100px]:col-start-1 [main_&]:min-[1100px]:row-start-2"><Composer thread={thread} field={field} compact={compact} /></div>
        <aside className="grid min-h-0 min-w-0 content-start gap-3 overflow-y-auto overscroll-contain pb-3 max-h-[28dvh] [main_&]:min-[1100px]:max-h-none [main_&]:min-[1100px]:col-start-2 [main_&]:min-[1100px]:row-span-2 [main_&]:min-[1100px]:row-start-1 [main_&]:min-[1100px]:border-s [main_&]:min-[1100px]:border-line-soft [main_&]:min-[1100px]:pt-2 max-[700px]:pb-1" aria-label="queue">
          {!desktop && conversation && <div className="px-gutter">{idle
            ? <p ref={summaryRef} tabIndex={-1} className="m-0 flex min-h-target-coarse items-center px-2 font-mono text-xs text-muted tabular-nums outline-none focus-visible:focus-indicator">{counts}</p>
            : <Button ref={summaryRef} className="w-full justify-between! px-2!" aria-expanded={expanded} onClick={() => setExpanded((open) => !open)}>
              <span className="min-w-0 text-start wrap-anywhere tabular-nums">{thread.conversationId ? counts : 'queue'}</span><span className="shrink-0 text-muted">{expanded ? 'hide' : 'show'}</span>
            </Button>}</div>}
          <MainQueue thread={thread} collapsed={collapsed} fallback={() => summary.current} />
          <p className="sr-only" role="status" aria-live="polite">{thread.announcement}</p>
        </aside>
      </div>
    </>}
  </Surface>
}
