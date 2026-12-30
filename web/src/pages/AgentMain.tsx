import { type KeyboardEvent, type RefObject, useCallback, useEffect, useId, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react'
import { buttonStyle, Button, composing, focusLanding, Glyph, IconButton, Menu, Note, PageHeader, SearchField, StateMessage, StatusBadge, useDesktop } from '../ui'
import { Link, useNavigate } from 'react-router'
import type { ReactNode } from 'react'
import { useAgentPageContext } from '../AgentContextRef'
import { useLazyModule } from '../intentPrefetch'
import { actsOnOnePress } from '../onePress'
import { useUrlParams } from '../urlParams'
import { AgentAccounts } from './AgentAccounts'
import { AgentMemoryHeader } from './AgentMemoryHeader'
import { hostPanels, loadPanels, type Panel, PanelLanding, panelOf, panels } from './agentPanels'
import { type BlockKind, readReasoning, readSearchContext, readStep, type SearchContext, type SearchHit, searchMain } from './agentMainApi'
import { MainQueue } from './MainQueue'
import { AgentTranscript, scrollColumn } from './AgentTranscript'
import { useResidentThread } from './MainThreadOwner'
import { type MainThread } from './useMainThread'

// Step details and reasoning, read when a row opens.
const readers = { step: readStep, reasoning: readReasoning }
const cause = ({ status }: MainThread) => status.state === 'blocked' ? status.cause : ''
const causeText: Record<string, string> = {
  stream_interrupted: 'connection lost',
  socket_unavailable: 'engine socket unavailable',
  engine_unavailable: 'engine unavailable',
  protocol_mismatch: 'protocol mismatch',
  policy_mismatch: 'policy mismatch',
  z1_policy_mismatch: 'policy mismatch',
  mcp_unavailable: 'tools unavailable',
  reconciliation_invalid: 'session state mismatch',
  session_tools_restricted: 'session tools restricted',
  engine_rejected: 'engine rejected request',
}
// The body's loading and load-error lines; the header badge says `loading` or the same error.
const loadingText = 'loading main thread…'
const loadErrorText = 'cannot load the main thread. retrying…'
const causeLabel = (raw: string, kind: 'transport' | 'configuration') =>
  causeText[raw] ?? (kind === 'transport' ? 'connection lost' : 'configuration error')

function status(thread: MainThread): { text: string; tone: 'neutral' | 'warn' | 'bad' | 'good' } {
  const { kind, link } = thread
  // Before the first snapshot nothing below is known: say what is loading or what failed.
  if (!thread.conversationId) return thread.loadError ? { text: loadErrorText, tone: 'bad' } : { text: 'loading', tone: 'neutral' }
  if (kind === 'transport') return { text: `reconnecting (${causeLabel(cause(thread), 'transport')})`, tone: 'warn' }
  if (kind === 'configuration') return { text: `engine unavailable (${causeLabel(cause(thread), 'configuration')})`, tone: 'bad' }
  if (link === 'reconnecting') return { text: 'reconnecting (live updates)', tone: 'warn' }
  if (link === 'connecting') return { text: 'connecting', tone: 'neutral' }
  return { text: 'ready', tone: 'good' }
}

function blockDetail(kind: BlockKind) {
  return kind === 'transport' ? 'showing committed messages only. you can still send: a message waits here and retries until the agent takes it.'
    : 'sending is off until the engine configuration is fixed. queued messages stay queued and you can cancel them.'
}

const blockTone = (kind: BlockKind) => kind === 'configuration' ? 'danger' : 'warn'
const toneText = { danger: 'text-danger', warn: 'text-orange' } as const

function Composer({ thread, field, compact, query, onQueryChange }: {
  thread: MainThread
  field: RefObject<HTMLTextAreaElement | null>
  compact: boolean
  query: string
  onQueryChange: (value: string) => void
}) {
  const { delivery, kind, active } = thread
  const id = useId()
  const hint = useId()
  const searchDesc = useId()
  const loading = !thread.conversationId
  const { outgoing } = delivery
  const { context, removeContext } = useAgentPageContext()
  const blocked = loading || kind === 'configuration'
  const stopBusy = !!active && thread.queueBusy.has(active.event_id)
  const stopping = !!active && active.abort_requested
  // The turn whose stop write failed (keyed by event_id so a later turn never inherits it).
  const [stopFailedId, setStopFailedId] = useState<string | null>(null)
  const stopFailed = !!active && stopFailedId === active.event_id
  // If the stop control unmounts while focused (turn ended), land focus on the composer instead of dropping to `body`.
  const bindStop = useCallback((el: HTMLButtonElement | null) => {
    if (!el) return
    const release = actsOnOnePress(el)
    return () => {
      const hadFocus = document.activeElement === el
      release?.()
      if (hadFocus) queueMicrotask(() => {
        if (field.current?.isConnected && (!document.activeElement || document.activeElement === document.body)) {
          focusLanding(field.current)
        }
      })
    }
  }, [field])
  // Kept while a query is active, so the field does not move under the typing.
  const showOlderDesc = !compact && thread.hasOlder && !query.trim()
  // The live region holds only this text; the error alert and the stop-retrying control sit beside it.
  const line = outgoing?.retrying ? <span className="text-orange">sending, retrying (attempt {outgoing.attempt + 1})</span>
    : outgoing ? 'sending…'
    : loading ? (thread.loadError ? 'sending is off until the thread loads.' : '')
    : kind !== 'ready' ? <>{delivery.notice && `${delivery.notice} `}<span className={toneText[blockTone(kind)]}>{blockDetail(kind)}</span></>
    : delivery.error ? undefined
    : delivery.notice ? delivery.notice
    : <span className="hidden pointer-fine:inline">enter to send, shift+enter for a new line</span>
  return <div className="mx-auto box-border grid w-full max-w-[46rem] flex-none grid-cols-[minmax(0,1fr)] gap-2 px-gutter pt-3 pb-[max(12px,env(safe-area-inset-bottom))] max-[700px]:pt-2">
    <form className="grid grid-cols-[minmax(0,1fr)] gap-1.5 bg-toolbar px-2.5 py-2.5 has-[textarea:focus-visible]:focus-indicator max-[700px]:py-2"
      onSubmit={(event) => { event.preventDefault(); if (blocked) return; delivery.send(context && { kind: context.kind, id: context.id }); field.current?.focus() }}>
      {context && <Button className="ghost justify-self-start" onClick={removeContext} aria-label={`remove context: ${context.label}`}>context: {context.label} <Glyph name="close" /></Button>}
      <label className="sr-only" htmlFor={id}>message to the main agent</label>
      <div className="flex items-end gap-[8px]">
        {/* Blocked: read-only, not disabled, so a kept draft can still be selected and copied. */}
        <textarea id={id} ref={field} data-primitive="" rows={1} aria-describedby={hint} aria-disabled={blocked || undefined}
          className="input box-border field-sizing-content min-w-0 flex-1 min-h-target-pointer max-h-[200px] resize-none overflow-auto rounded-control border-0 bg-transparent p-[8px] font-sans text-base focus-visible:outline-none aria-disabled:text-muted pointer-coarse:min-h-target-coarse [@media(max-width:700px)]:text-input-touch"
          placeholder={blocked ? 'sending is off' : 'write a message'} readOnly={blocked || !!outgoing}
          value={outgoing?.text ?? delivery.text} onChange={(event) => delivery.edit(event.target.value)}
          onKeyDown={(event) => {
            if (event.key !== 'Enter' || event.shiftKey || event.altKey || event.ctrlKey || event.metaKey || composing(event)
              || !window.matchMedia('(pointer: fine)').matches) return
            event.preventDefault()
            event.currentTarget.form?.requestSubmit()
          }} />
        {active && <Button ref={bindStop} className="shrink-0" busy={stopBusy} disabled={stopping} failed={stopFailed}
          aria-label={stopping ? 'stopping running turn' : 'stop running turn'}
          onClick={() => {
            const eventId = active.event_id
            void thread.stop(active).then((ok) => {
              setStopFailedId(ok ? null : eventId)
              if (ok && field.current) focusLanding(field.current)
            })
          }}>
          {stopping ? 'stopping…' : 'stop'}
        </Button>}
        <Button type="submit" className="primary w-target-pointer shrink-0 px-0! pointer-coarse:w-target-coarse disabled:bg-transparent! disabled:text-muted! disabled:opacity-45!"
          aria-label="send message" title="send message" busy={!!outgoing && !outgoing.retrying}
          disabled={blocked || !!outgoing || !delivery.text.trim()} failed={!!delivery.error}><Glyph name="up" /></Button>
      </div>
      <div id={hint} className="flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-1 px-2 font-sans text-2xs text-muted empty:hidden">
        {line !== undefined && <span className="min-w-0 wrap-anywhere" aria-live="polite">{line}</span>}
        {!outgoing && delivery.error && <span className="min-w-0 text-danger wrap-anywhere" role="alert">{delivery.error}</span>}
        {outgoing?.retryAt && <Button onClick={() => { delivery.stopRetrying(); field.current?.focus() }}>stop retrying</Button>}
      </div>
    </form>
    {!compact && <div className="grid grid-cols-[minmax(0,1fr)] gap-1 [&_.search-field]:w-full [&_.search-field]:bg-toolbar max-[700px]:[&_.search-field_input]:h-target-coarse [&_.search-clear]:right-0! [&_.search-clear]:[--spacing-target-pointer:40px]! [&_.search-clear]:justify-items-center! [&_.search-clear]:pr-0! max-[700px]:[&_.search-clear]:size-target-coarse! [&_.search-field:has(.search-clear)_input]:pr-10! pointer-coarse:[&_.search-field:has(.search-clear)_input]:pr-11! max-[700px]:[&_.search-field:has(.search-clear)_input]:pr-11!">
      <SearchField label="search the main thread" placeholder="search the main thread" value={query} onChange={(value) => onQueryChange(value.slice(0, 200))}
        onEscape={() => { if (query) return false; field.current?.focus(); return true }} describedBy={showOlderDesc ? searchDesc : undefined} />
      {showOlderDesc && <p id={searchDesc} className="m-0 px-2 font-sans text-2xs text-muted">showing the newest 200 messages. search to find older ones.</p>}
    </div>}
  </div>
}

// Empty, loading, error, and search states: one placement, in the transcript's centered column.
const stateColumn = 'mx-auto box-border w-full max-w-[46rem] [&_.page-state]:max-w-none [&_.page-state_p]:leading-(--text-base--line-height)!'
function ThreadState({ message, alert }: { message: string; alert?: boolean }) {
  return <div className={stateColumn}><StateMessage role={alert ? 'alert' : undefined} message={message} /></div>
}

function Search({ query }: { query: string }) {
  const [result, setResult] = useState<{ q: string; hits?: SearchHit[]; error?: true }>()
  const [selected, setSelected] = useState<string | null>(null)
  const [context, setContext] = useState<{ id: string; value?: SearchContext; error?: true }>()
  const [retry, setRetry] = useState(0)
  const returnTo = useRef<string | null>(null)
  const hitButtons = useRef(new Map<string, HTMLButtonElement>())
  useEffect(() => {
    const ctrl = new AbortController()
    const timer = setTimeout(() => void searchMain(query, ctrl.signal).then((hits) => { if (!ctrl.signal.aborted) setResult({ q: query, hits }) },
      () => { if (!ctrl.signal.aborted) setResult({ q: query, error: true }) }), 250)
    return () => { clearTimeout(timer); ctrl.abort() }
  }, [query])
  useEffect(() => {
    if (!selected) return
    const ctrl = new AbortController()
    void readSearchContext(selected, ctrl.signal).then((value) => { if (!ctrl.signal.aborted) setContext({ id: selected, value }) },
      () => { if (!ctrl.signal.aborted) setContext({ id: selected, error: true }) })
    return () => ctrl.abort()
  }, [selected, retry])
  useLayoutEffect(() => {
    if (selected || !returnTo.current) return
    hitButtons.current.get(returnTo.current)?.focus()
    returnTo.current = null
  }, [selected])
  const current = result?.q === query ? result : undefined
  const shown = context?.id === selected ? context : undefined
  // The transcript's column and gutter, so results keep the composer's edges.
  return <div className="@container flex min-h-0 flex-1 flex-col">{selected ? <>
    <div className="mx-auto box-border grid w-full max-w-[46rem] flex-none gap-1 px-gutter pt-3 pb-2">
      <div className="flex items-center justify-between gap-3">
        <Button className="ghost" onClick={() => { returnTo.current = selected; setSelected(null) }}>back to results</Button>
        <span className="font-sans text-2xs text-muted">message in context</span>
      </div>
      {shown?.value && <p className="m-0 font-sans text-2xs text-muted">showing nearby messages{shown.value.has_before || shown.value.has_after
        ? ` · more ${shown.value.has_before && shown.value.has_after ? 'before and after' : shown.value.has_before ? 'before' : 'after'}` : ''}</p>}
    </div>
    {shown?.error ? <div className={stateColumn}><StateMessage role="alert" message="cannot load the matching message." />
      <Button onClick={() => { setContext(undefined); setRetry((value) => value + 1) }}>retry</Button></div>
      : !shown?.value ? <div className={stateColumn}><StateMessage message="loading nearby messages…" /></div>
      : <AgentTranscript view={{ messages: shown.value.messages, live: [], running: false, loaded: true }} sending={false}
        read={readers} targetId={shown.value.target_id} />}
  </> : <div className="min-h-0 flex-1 overflow-y-auto [scrollbar-gutter:stable]" role="region" aria-label="search results" tabIndex={0}>
    <div className={`${scrollColumn} [&_.page-state]:max-w-none [&_.page-state]:px-0 [&_.page-state_p]:leading-(--text-base--line-height)!`}>
      {current?.error ? <StateMessage role="alert" message="cannot search the main thread." />
        : !current?.hits ? <StateMessage message="searching…" />
        : !current.hits.length ? <StateMessage message="no matching messages." />
        : <>
          <p className="m-0 pt-4 pb-2 font-sans text-2xs text-muted tabular-nums" role="status">{current.hits.length === 1 ? '1 message' : `${current.hits.length} messages`}</p>
          <ol className="my-0 box-border grid w-full list-none gap-0 p-0 pb-3">{current.hits.map((hit) =>
            <li key={hit.message_id} className="odd:bg-stripe">
              <button type="button" className="grid w-full gap-1 px-3 py-2 text-start hover:bg-hover focus-visible:focus-indicator"
                ref={(node) => { if (node) hitButtons.current.set(hit.message_id, node); else hitButtons.current.delete(hit.message_id) }}
                onClick={() => setSelected(hit.message_id)}>
                <span className="font-sans text-2xs text-muted">{hit.role === 'user' ? 'you' : hit.role} · show in context</span>
                <span className="whitespace-pre-wrap font-sans text-base wrap-anywhere">{hit.snippet.map(({ text, hit: match }, i) =>
                  match ? <mark className="bg-picked text-fg" key={i}>{text}</mark> : text)}</span>
              </button>
            </li>)}</ol>
        </>}
    </div>
  </div>}</div>
}

// Opened before the panel views arrive, a panel shows its loading line (memory keeps its header) and takes focus there at
// once, as the panel's heading would; a failed load moves it to retry. Focus moves only while it is still in that slot
// (or lost with it), and the arriving views take it only then: a reader who moved on keeps focus where it is.
function PanelView({ panel, onClose }: { panel: Panel; onClose: () => void }) {
  const { module, failed, retry } = useLazyModule(loadPanels)
  const late = useRef(!module)
  const opened = useRef(false)
  const slot = useRef<HTMLDivElement>(null)
  const line = useRef<HTMLDivElement>(null)
  const retryButton = useRef<HTMLButtonElement>(null)
  const lost = (held: Element | null) => !held || held === document.body || !!slot.current?.contains(held)
  useEffect(() => {
    if (module) { late.current = false; return }
    if (opened.current && !lost(document.activeElement)) return
    opened.current = true
    const landing = failed ? retryButton.current : panel === 'memory' ? slot.current!.querySelector('h1') : line.current
    if (landing) focusLanding(landing)
  }, [module, failed])
  if (module) return <PanelLanding value={() => !late.current || lost(document.activeElement)}>
    <module.AgentPanel panel={panel} onClose={onClose} />
  </PanelLanding>
  const label = panels.find((row) => row.panel === panel)!.label
  return <div ref={slot} className="contents">
    {panel === 'memory' && <AgentMemoryHeader />}
    <div ref={line} tabIndex={-1} className={`${stateColumn} outline-none focus-visible:focus-indicator`}>
      {failed ? <Note role="alert">cannot load {label}. check the connection, then retry.{' '}
        <Button ref={retryButton} onClick={retry}>retry</Button></Note> : <StateMessage role="status" message={`loading ${label}…`} />}
    </div>
  </div>
}

// A held Enter or Space repeats its keydown; on a queue control each repeat would act on whatever has focus
// next. Only a fresh key press acts there.
function ignoreHeldKeys(event: KeyboardEvent) {
  if (event.repeat && (event.key === 'Enter' || event.key === ' ') && event.target instanceof HTMLButtonElement
    && event.target.closest('[data-event]')) event.preventDefault()
}

// A wide header shows each panel as a link; a narrower one folds them into one menu so the title keeps its line.
// Wide enough for the title and subtitle with its ready badge on one line beside five panel links (requests,
// watchers, memory, tools, legacy history) and a signed-in account usage pill.
const useMedia = (media: string) => useSyncExternalStore((change) => {
  const query = window.matchMedia(media)
  query.addEventListener('change', change)
  return () => query.removeEventListener('change', change)
}, () => window.matchMedia(media).matches)
const panelLink = `button ${buttonStyle} h-target-pointer min-h-target-pointer pointer-coarse:h-target-coarse pointer-coarse:min-h-target-coarse`

export function Component() {
  return <AgentMain />
}

export function AgentMain({ dockControls, fieldRef }: { dockControls?: ReactNode; fieldRef?: RefObject<HTMLTextAreaElement | null> }) {
  const thread = useResidentThread()
  const compact = !!dockControls
  const desktop = useDesktop() && !compact
  const panelLinks = useMedia('(min-width: 1240px)') && desktop
  // The page from 1100 px keeps the queue column at all times, so the thread column never changes width.
  const queueColumn = useMedia('(min-width: 1100px)') && !compact
  const params = useUrlParams()
  const navigate = useNavigate()
  const panel = compact ? null : panelOf(params)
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
  const q = query.trim().slice(0, 200)
  const conversation = !!thread.conversationId
  // The panel views load once the thread's first read has settled, so they never compete with it.
  const settled = conversation || !!thread.loadError
  useEffect(() => { if (!compact && settled) loadPanels().catch(() => {}) }, [compact, settled])
  useEffect(() => compact ? undefined : hostPanels(), [compact])
  const empty = conversation && !thread.messages.length && !thread.live.length && !thread.partial
  // Compact/phone views fold the queue into one summary row and keep its slot while loaded so the composer does not shift.
  const waiting = queue.filter((item) => item.event_id !== active?.event_id).length
  // Nothing to expand: the summary is plain text, not a toggle.
  const idle = conversation && !active && !waiting
  const summarySlot = !desktop && conversation
  const showQueueAside = !!(active || waiting > 0 || thread.queueError || thread.stoppedFromWeb || summarySlot)
  const collapsed = !desktop && (!expanded || idle)
  const counts = `${active ? 'running 1' : 'idle'} · waiting ${waiting}`
  const Surface = compact ? 'section' : 'main'
  const badge = <span className="[&>span]:leading-(--text-2xs--line-height)!"><StatusBadge tone={shown.tone} role="status" aria-live="polite">{shown.text}</StatusBadge></span>
  return <Surface onKeyDownCapture={ignoreHeldKeys} className={`agent-main mx-auto box-border flex min-h-0 h-full w-full max-w-data flex-col ${compact ? '' : 'px-12 pt-6 max-[900px]:px-5 max-[700px]:px-0 max-[700px]:pt-2 max-[700px]:[&_button]:min-h-target-coarse'}`}>
    {compact ? <header className="flex min-w-0 items-center gap-2 bg-toolbar px-gutter">
      <span className="me-auto font-sans text-base font-normal">main agent</span>
      <span className="[&>span]:leading-(--text-2xs--line-height)!"><StatusBadge tone={shown.tone}>{shown.text}</StatusBadge></span>
      {dockControls}
    </header> : panel === 'memory' ? null : <><title>main agent · neenmachine</title>
    <div className="mb-2 shrink-0 max-[700px]:mb-1 max-[700px]:px-gutter [&_header_p]:leading-(--text-sm--line-height)!">
      {/* The phone gives the badge the full width under the title row, so a long block reason does not wrap narrow. */}
      <PageHeader title="main agent" description={desktop && <span className="inline-flex flex-wrap items-baseline gap-x-2 text-sm">
        <span>one thread for web and imessage.</span>{' '}{badge}
      </span>} action={!panel && <div className="flex flex-wrap items-center gap-1">
        <div className="inline-flex justify-end min-[701px]:min-w-[8.5rem]"><AgentAccounts thread={thread} /></div>
        {panelLinks ? panels.map(({ panel, label }) => <Link key={panel} to={`/agent?${panel}`} className={panelLink}
          ref={(el) => { if (el) openers.current.set(panel, el); else openers.current.delete(panel) }}>{label}</Link>)
          : <Menu label="agent panels" trigger={<IconButton ref={panelMenu} aria-label="agent panels" title="agent panels"><Glyph name="more" /></IconButton>}>
            {panels.map(({ panel, label }) => <button key={panel} type="button" onClick={() => navigate(`/agent?${panel}`)}>{label}</button>)}
          </Menu>}
      </div>} />
      {!desktop && <div className="mt-1">{badge}</div>}
    </div></>}
    {panel ? <PanelView panel={panel} onClose={close} /> : <>
      <div className="grid min-h-0 flex-1 grid-cols-[minmax(0,1fr)] grid-rows-[minmax(0,1fr)_auto_auto] [main_&]:min-[1100px]:grid-cols-[minmax(0,1fr)_minmax(16rem,22rem)] [main_&]:min-[1100px]:grid-rows-[minmax(0,1fr)_auto]">
        <div className="flex min-h-0 min-w-0 flex-col">
          {q ? <Search key={q} query={q} /> : thread.loadError && !conversation
            ? <ThreadState alert message={loadErrorText} />
            : !conversation ? <ThreadState message={loadingText} />
            : empty ? <ThreadState message="no messages yet. write below or text the agent." />
            : <AgentTranscript view={{ messages: thread.messages, live: thread.live, partial: thread.partial, running: !!active,
              loaded: conversation }} sending={!!thread.delivery.outgoing} read={readers} />}
        </div>
        <div className="min-w-0 [main_&]:min-[1100px]:col-start-1 [main_&]:min-[1100px]:row-start-2"><Composer thread={thread} field={field} compact={compact} query={query} onQueryChange={setQuery} /></div>
        <aside className={!showQueueAside && !queueColumn ? 'sr-only' : 'grid min-h-0 min-w-0 content-start gap-3 overflow-y-auto overscroll-contain pb-3 max-h-[28dvh] [main_&]:min-[1100px]:max-h-none [main_&]:min-[1100px]:col-start-2 [main_&]:min-[1100px]:row-span-2 [main_&]:min-[1100px]:row-start-1 [main_&]:min-[1100px]:border-s [main_&]:min-[1100px]:border-line-soft [main_&]:min-[1100px]:pt-2 max-[700px]:pb-1'} aria-label="queue">
          {summarySlot && <div className="px-gutter">
            {idle
              ? <p ref={summaryRef} tabIndex={-1} className="m-0! box-border flex min-h-target-pointer items-center px-2 font-sans text-xs text-muted tabular-nums outline-none focus-visible:focus-indicator pointer-coarse:min-h-target-coarse max-[700px]:min-h-target-coarse">queue · idle</p>
              : <Button ref={summaryRef} className="w-full justify-between! px-2! no-underline! max-[700px]:min-h-target-coarse" aria-expanded={expanded} onClick={() => setExpanded((open) => !open)}>
                <span className="min-w-0 text-start wrap-anywhere tabular-nums">queue · {counts}</span>
                <span className={`shrink-0 transition-transform duration-150 motion-reduce:transition-none ${expanded ? 'rotate-90' : ''}`} aria-hidden="true"><Glyph name="chevron" /></span>
              </Button>}
          </div>}
          {(showQueueAside || queueColumn) && <MainQueue thread={thread} collapsed={collapsed} hideHeading={!desktop} fallback={() => summary.current ?? field.current} />}
          <p className="sr-only" role="status" aria-live="polite">{thread.announcement}</p>
        </aside>
      </div>
    </>}
  </Surface>
}
