import { type KeyboardEvent, type RefObject, useCallback, useEffect, useId, useRef, useState, useSyncExternalStore } from 'react'
import { Button, composing, focusLanding, Glyph, IconButton, Menu, PageHeader, SearchField, StateMessage, StatusBadge, useDesktop } from '../ui'
import { useNavigate } from 'react-router'
import type { ReactNode } from 'react'
import { useAgentPageContext } from '../AgentContextRef'
import { useLazyModule } from '../intentPrefetch'
import { actsOnOnePress } from '../onePress'
import { useUrlParams } from '../urlParams'
import { AgentAccounts } from './AgentAccounts'
import { AgentMemoryHeader } from './AgentMemoryHeader'
import { OutageSurface, SurfaceAlert, useReadFailure, useRefusal } from './agentOutage'
import { hostPanels, loadPanels, type Panel, PanelLanding, panelOf, panels } from './agentPanels'
import { type BlockKind, readReasoning, readStep, type SearchHit, searchMain } from './agentMainApi'
import { MainQueue } from './MainQueue'
import { hostLine } from './hostEvent'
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
// The body's loading line.
const loadingText = 'loading main thread…'
const causeLabel = (raw: string, kind: 'transport' | 'configuration') =>
  causeText[raw] ?? (kind === 'transport' ? 'connection lost' : 'configuration error')

// Only a problem has a status: a ready or loading thread shows none (the body says what is loading or failed).
function problem(thread: MainThread): { text: string; tone: 'warn' | 'bad' } | undefined {
  const { kind, link } = thread
  if (!thread.conversationId) return undefined
  if (kind === 'transport') return { text: `reconnecting (${causeLabel(cause(thread), 'transport')})`, tone: 'warn' }
  if (kind === 'configuration') return { text: `engine unavailable (${causeLabel(cause(thread), 'configuration')})`, tone: 'bad' }
  if (link === 'reconnecting') return { text: 'reconnecting (live updates)', tone: 'warn' }
  return undefined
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
  const showOlderDesc = !compact && thread.hasOlder
  const shown = problem(thread)
  const errorId = useId()
  useRefusal(!outgoing && delivery.error)
  // The live region holds only this text; the error and the stop-retrying control sit beside it.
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
          className="input box-border field-sizing-content min-w-0 flex-1 min-h-target-pointer max-h-[200px] resize-none overflow-auto rounded-control border-0 bg-transparent p-[8px] font-mono text-base focus-visible:outline-none aria-disabled:text-muted pointer-coarse:min-h-target-coarse [@media(max-width:700px)]:text-input-touch"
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
          aria-label="send message" title="send message" aria-describedby={!outgoing && delivery.error ? errorId : undefined} busy={!!outgoing && !outgoing.retrying}
          disabled={blocked || !!outgoing || !delivery.text.trim()} failed={!!delivery.error}><Glyph name="up" /></Button>
      </div>
      <div id={hint} className="flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-1 px-2 font-mono text-2xs text-muted empty:hidden">
        {/* The one place the thread's state shows, and only when something is wrong: the composer it affects, page and dock alike. */}
        {shown && <span className="[&>span]:leading-(--text-2xs--line-height)!" aria-hidden="true"><StatusBadge tone={shown.tone}>{shown.text}</StatusBadge></span>}
        <span className="agent-thread-state sr-only" role="status" aria-live="polite">{shown?.text}</span>
        {line !== undefined && <span className="min-w-0 wrap-anywhere" aria-live="polite">{line}</span>}
        {!outgoing && delivery.error && <span id={errorId} className="min-w-0 text-danger wrap-anywhere">{delivery.error}</span>}
        {outgoing?.retryAt && <Button onClick={() => { delivery.stopRetrying(); field.current?.focus() }}>stop retrying</Button>}
      </div>
    </form>
    {!compact && <div className="grid grid-cols-[minmax(0,1fr)] gap-1 [&_.search-field]:w-full [&_.search-field]:bg-toolbar max-[700px]:[&_.search-field_input]:h-target-coarse [&_.search-clear]:right-0! [&_.search-clear]:[--spacing-target-pointer:40px]! [&_.search-clear]:justify-items-center! [&_.search-clear]:pr-0! max-[700px]:[&_.search-clear]:size-target-coarse! [&_.search-field:has(.search-clear)_input]:pr-10! pointer-coarse:[&_.search-field:has(.search-clear)_input]:pr-11! max-[700px]:[&_.search-field:has(.search-clear)_input]:pr-11!">
      <SearchField label="search the main thread" placeholder="search the main thread" value={query} onChange={(value) => onQueryChange(value.slice(0, 200))}
        onEscape={() => { if (query) return false; field.current?.focus(); return true }} describedBy={showOlderDesc ? searchDesc : undefined} />
      {showOlderDesc && <p id={searchDesc} className={query ? 'm-0 px-2 font-mono text-2xs text-muted' : 'sr-only'}>showing the newest 200 messages. search to find older ones.</p>}
    </div>}
  </div>
}

// Empty, loading, error, and search states: one placement, in the transcript's centered column.
const stateColumn = 'mx-auto box-border w-full max-w-[46rem] [&_.page-state]:max-w-none [&_.page-state_p]:leading-(--text-base--line-height)!'
function ThreadState({ message }: { message: string }) {
  return <div className={stateColumn}><StateMessage message={message} /></div>
}

// A host event's hit shows its human line, never its stored JSON: the query's words are marked where the line has them
// (the server matches the same words, each as a prefix).
function marked(line: string, query: string) {
  const words = query.match(/[\p{L}\p{N}]+/gu)
  if (!words) return [{ text: line, hit: false }]
  return line.split(new RegExp(`(${words.join('|')})`, 'giu')).map((text, i) => ({ text, hit: i % 2 === 1 })).filter((part) => part.text)
}

function Search({ query }: { query: string }) {
  const [result, setResult] = useState<{ q: string; hits?: SearchHit[]; error?: true }>()
  // Set by the alert's retry: reads the same query again at once.
  const [attempt, setAttempt] = useState(0)
  const now = useRef(false)
  useEffect(() => {
    const wait = now.current ? 0 : 250
    now.current = false
    const ctrl = new AbortController()
    const timer = setTimeout(() => void searchMain(query, ctrl.signal).then((hits) => { if (!ctrl.signal.aborted) setResult({ q: query, hits }) },
      () => { if (!ctrl.signal.aborted) setResult({ q: query, error: true }) }), wait)
    return () => { clearTimeout(timer); ctrl.abort() }
  }, [query, attempt])
  const current = result?.q === query ? result : undefined
  useReadFailure(current?.error && 'cannot search the main thread.', () => { now.current = true; setResult(undefined); setAttempt((n) => n + 1) })
  // The transcript's column and gutter, so results keep the composer's edges.
  return <div className="@container flex min-h-0 flex-1 flex-col"><div className="min-h-0 flex-1 overflow-y-auto [scrollbar-gutter:stable]" role="region" aria-label="search results" tabIndex={0}>
    <div className={`${scrollColumn} [&_.page-state]:max-w-none [&_.page-state]:px-0 [&_.page-state_p]:leading-(--text-base--line-height)!`}>
      {current?.error ? null
        : !current?.hits ? <StateMessage message="searching…" />
        : !current.hits.length ? <StateMessage message="no matching messages." />
        : <>
          <p className="sr-only" role="status">{current.hits.length === 1 ? '1 message' : `${current.hits.length} messages`}</p>
          <ol className="my-0 box-border grid w-full list-none gap-0 p-0 pt-3 pb-3">{current.hits.map((hit) => {
            const host = hit.role === 'user' ? hostLine(hit.snippet.map((part) => part.text).join('')) : null
            return <li key={hit.message_id} className="grid gap-1 px-3 py-2 odd:bg-stripe">
              <span className="font-mono text-2xs text-muted">{host !== null ? 'host event' : hit.role === 'user' ? 'you' : hit.role}</span>
              <p className="m-0 whitespace-pre-wrap font-mono text-base wrap-anywhere">{(host !== null ? marked(host, query) : hit.snippet).map(({ text, hit: match }, i) =>
                match ? <mark className="bg-picked text-fg" key={i}>{text}</mark> : text)}</p>
            </li>
          })}</ol>
        </>}
    </div>
  </div></div>
}

// Opened before the panel views arrive, a panel shows its loading line (memory keeps its header) and takes focus there at
// once, as the panel's heading would; a failed load keeps it on that line (the retry is the surface's alert). Focus moves only while it is still in that slot
// (or lost with it), and the arriving views take it only then: a reader who moved on keeps focus where it is.
function PanelView({ panel, onClose }: { panel: Panel; onClose: () => void }) {
  const { module, failed, retry } = useLazyModule(loadPanels)
  const label = panels.find((row) => row.panel === panel)!.label
  useReadFailure(!module && failed && `cannot load ${label}. check the connection, then retry.`, retry)
  const late = useRef(!module)
  const opened = useRef(false)
  const slot = useRef<HTMLDivElement>(null)
  const line = useRef<HTMLDivElement>(null)
  const lost = (held: Element | null) => !held || held === document.body || !!slot.current?.contains(held)
  useEffect(() => {
    if (module) { late.current = false; return }
    if (opened.current && !lost(document.activeElement)) return
    opened.current = true
    const landing = panel === 'memory' && !failed ? slot.current!.querySelector('h1') : line.current
    if (landing) focusLanding(landing)
  }, [module, failed])
  if (module) return <PanelLanding value={() => !late.current || lost(document.activeElement)}>
    <module.AgentPanel panel={panel} onClose={onClose} />
  </PanelLanding>
  return <div ref={slot} className="contents">
    {panel === 'memory' && <AgentMemoryHeader />}
    <div ref={line} tabIndex={-1} className={`${stateColumn} outline-none focus-visible:focus-indicator`}>
      {/* A failed load is the surface's alert, with its retry. */}
      <StateMessage role="status" message={failed ? `${label} did not load.` : `loading ${label}…`} />
    </div>
  </div>
}

// A held Enter or Space repeats its keydown; on a queue control each repeat would act on whatever has focus
// next. Only a fresh key press acts there.
function ignoreHeldKeys(event: KeyboardEvent) {
  if (event.repeat && (event.key === 'Enter' || event.key === ' ') && event.target instanceof HTMLButtonElement
    && event.target.closest('[data-event]')) event.preventDefault()
}

const useMedia = (media: string) => useSyncExternalStore((change) => {
  const query = window.matchMedia(media)
  query.addEventListener('change', change)
  return () => query.removeEventListener('change', change)
}, () => window.matchMedia(media).matches)

// The page is one surface (its problems are one alert); the dock is another (AgentDock).
export function Component() {
  return <OutageSurface><AgentMain /></OutageSurface>
}

// `onLeave`: the dock's close, called when a settings entry opens a panel on the agent page.
export function AgentMain({ dockControls, fieldRef, onLeave }: { dockControls?: ReactNode; fieldRef?: RefObject<HTMLTextAreaElement | null>; onLeave?: () => void }) {
  const thread = useResidentThread()
  // A failed snapshot read, cold or loaded, whatever the body shows (thread, search, or a panel); its retry reads it now.
  useReadFailure(thread.loadError, thread.reread)
  const compact = !!dockControls
  const desktop = useDesktop() && !compact
  // The page from 1100 px keeps the queue column at all times, so the thread column never changes width.
  const queueColumn = useMedia('(min-width: 1100px)') && !compact
  const params = useUrlParams()
  const navigate = useNavigate()
  const panel = compact ? null : panelOf(params)
  const [query, setQuery] = useState('')
  const [expanded, setExpanded] = useState(false)
  const [accountsOpen, setAccountsOpen] = useState(false)
  const panelMenu = useRef<HTMLButtonElement>(null)
  const ownField = useRef<HTMLTextAreaElement>(null)
  const field = fieldRef ?? ownField
  const summary = useRef<HTMLElement | null>(null)
  const summaryRef = (el: HTMLElement | null) => { summary.current = el }
  // Closing a panel (its back button or browser Back) returns focus to the settings menu that opened it.
  const shownPanel = useRef(panel)
  useEffect(() => {
    if (!panel && shownPanel.current) panelMenu.current?.focus()
    shownPanel.current = panel
  }, [panel])
  const close = () => navigate('/agent', { replace: true })
  const { active, queue } = thread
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
  // One settings entry, page and dock alike: accounts and limits, then every panel. A panel opens on the agent page, so the
  // dock closes behind it.
  const settings = <>
    <Menu label="agent settings" trigger={<IconButton ref={panelMenu} aria-label="agent settings" title="agent settings"><Glyph name="more" /></IconButton>}>
      <button type="button" aria-haspopup="dialog" onClick={() => { panelMenu.current?.focus(); setAccountsOpen(true) }}>accounts and limits…</button>
      {panels.map(({ panel, label }) => <button key={panel} type="button" onClick={() => { navigate(`/agent?${panel}`); onLeave?.() }}>{label}</button>)}
    </Menu>
    {/* A modal of its own: its outage is announced inside it. */}
    <OutageSurface><AgentAccounts thread={thread} open={accountsOpen} onOpenChange={setAccountsOpen} returnFocus={() => panelMenu.current} /></OutageSurface>
  </>
  return <Surface onKeyDownCapture={ignoreHeldKeys} className={`agent-main mx-auto box-border flex min-h-0 h-full w-full max-w-data flex-col ${compact ? '' : 'px-12 pt-6 max-[900px]:px-5 max-[700px]:px-0 max-[700px]:pt-2 max-[700px]:[&_button]:min-h-target-coarse'}`}>
    {compact ? <header className="flex min-w-0 items-center gap-2 bg-toolbar px-gutter">
      <span className="me-auto font-mono text-base font-normal">main agent</span>
      {settings}
      {dockControls}
    </header> : panel === 'memory' ? null : <><title>main agent · neenmachine</title>
    <div className="mb-2 shrink-0 max-[700px]:mb-1 max-[700px]:px-gutter">
      <PageHeader title="main agent" action={!panel && settings} />
    </div></>}
    <SurfaceAlert className={`shrink-0 py-2 ${compact ? 'px-gutter' : 'max-[700px]:px-gutter'}`} />
    {panel ? <PanelView panel={panel} onClose={close} /> : <>
      <div className="grid min-h-0 flex-1 grid-cols-[minmax(0,1fr)] grid-rows-[minmax(0,1fr)_auto_auto] [main_&]:min-[1100px]:grid-cols-[minmax(0,1fr)_minmax(16rem,22rem)] [main_&]:min-[1100px]:grid-rows-[minmax(0,1fr)_auto]">
        <div className="flex min-h-0 min-w-0 flex-col">
          {q ? <Search query={q} /> : thread.loadError && !conversation ? null
            : !conversation ? <ThreadState message={loadingText} />
            : empty ? <ThreadState message="no messages yet. write below or text the agent." />
            : <AgentTranscript view={{ messages: thread.messages, live: thread.live, partial: thread.partial, running: !!active,
              loaded: conversation }} sending={!!thread.delivery.outgoing} read={readers} />}
        </div>
        <div className="min-w-0 [main_&]:min-[1100px]:col-start-1 [main_&]:min-[1100px]:row-start-2"><Composer thread={thread} field={field} compact={compact} query={query} onQueryChange={setQuery} /></div>
        <aside className={!showQueueAside && !queueColumn ? 'sr-only' : 'grid min-h-0 min-w-0 content-start gap-3 overflow-y-auto overscroll-contain pb-3 max-h-[28dvh] [main_&]:min-[1100px]:max-h-none [main_&]:min-[1100px]:col-start-2 [main_&]:min-[1100px]:row-span-2 [main_&]:min-[1100px]:row-start-1 [main_&]:min-[1100px]:border-s [main_&]:min-[1100px]:border-line-soft [main_&]:min-[1100px]:pt-2 max-[700px]:pb-1'} aria-label="queue">
          {summarySlot && <div className="px-gutter">
            {/* Idle: an empty slot of the summary's height, so the composer does not move when a turn starts. */}
            {idle
              ? <div aria-hidden="true" className="min-h-target-pointer pointer-coarse:min-h-target-coarse max-[700px]:min-h-target-coarse" />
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
