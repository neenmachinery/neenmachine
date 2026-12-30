// NM-260: watchers, the agent's stored filters over the activity stream. A hit is handed to the main agent as an event;
// the agent decides whether to text. Every operator write is a compare-and-set on the version this view read.
import { useOwnedRead, useOwnedValue, useOwnedWrite } from './agentOutage'
import { type FormEvent, type ReactNode, useEffect, useId, useRef, useState } from 'react'
import { Link, useLocation, useNavigate } from 'react-router'
import { kindLabel } from '../activityKinds'
import { Ago } from '../Time'
import { Button, Checkbox, Input, StateMessage, StatusBadge, buttonStyle } from '../ui'
import { useUrlParams } from '../urlParams'
import {
  createWatcher, deleteWatcher, type DryRun, type HitMessage, MainRefusal, pauseWatcher, readWatcher, readWatchers, readWatchHits, replaceWatcher,
  testWatcher, type WatchHit, type Watcher, type WatcherFilter, type WatcherRow, type WatcherSpec,
} from './agentMainApi'
import { AgentDetails } from './AgentDetails'
import { usePanelLanding } from './agentPanels'

const panel = (params: Record<string, string> = {}) => `/agent?${new URLSearchParams({ watchers: '', ...params })}`
// The refusal sentence the server wrote for a typed refusal, in the view's lowercase; else a generic one (a raw HTTP
// error has no code).
const failure = (error: unknown, fallback: string) => error instanceof MainRefusal && error.code
  ? error.message.charAt(0).toLowerCase() + error.message.slice(1) : fallback
const code = (error: unknown) => error instanceof MainRefusal ? error.code : ''
const outcomeTone = { delivered: 'good', refused_admission: 'warn', delivery_failed: 'bad', judge_unavailable: 'warn', judge_rejected: 'neutral', gap: 'bad', suppressed_open: 'neutral', recovery_not_needed: 'neutral' } as const
// A built-in alert's repeat while its key is still open was not handed on: the agent already has it.
const outcomeName: Partial<Record<string, string>> = { suppressed_open: 'already alerted' }
const label = (value: string) => value.replace(/_/g, ' ')
const fieldLabel = 'font-mono text-2xs font-medium text-muted'
const areaStyle = 'input box-border w-full min-h-(--spacing-target-coarse) resize-y rounded-control border border-line-control bg-canvas p-[8px] font-mono text-base text-fg placeholder:text-muted [@media(max-width:700px)]:text-input-touch pointer-coarse:text-input-touch focus-visible:[outline:var(--focus-ring-width)_solid_var(--color-fg)] focus-visible:outline-offset-(--focus-ring-offset)'
// Inputs take the textareas' border: one look for every field of the form.
const inputBox = 'border! border-line-control bg-canvas!'
const linkButton = `button ${buttonStyle} h-target-pointer min-h-target-pointer pointer-coarse:h-target-coarse pointer-coarse:min-h-target-coarse max-[700px]:h-target-coarse max-[700px]:min-h-target-coarse`
const rowLink = 'grid min-w-0 grid-cols-[minmax(0,1fr)] min-h-[47px] gap-1 px-gutter py-2 text-fg no-underline outline-none focus-visible:focus-indicator focus-visible:outline-offset-[-2px] hover:bg-hover pointer-coarse:min-h-target-coarse'

const staleWrite = 'the watcher changed since this view read it. nothing was changed; read it again, then retry.'
const writeText = (error: unknown) => code(error) === 'conflict' ? staleWrite
  : failure(error, 'the change is not confirmed. read the watcher again before retrying.')

// One report line for the last write: what happened, and for a stale view, the way to read it again.
// `read again` replaces itself, so `home` names where focus goes instead. A refused, stale, or unconfirmed change is
// the owned write's outcome on the surface's alert; the report keeps it as plain text.
function useOwnedChange(reread: () => void, home: () => void) {
  const [pending, setPending] = useState(false)
  const [outcome, setOutcome] = useState<{ tone: 'good' | 'warn' | 'danger'; text: string; stale?: true }>()
  const line = useRef<HTMLParagraphElement>(null)
  const owned = useOwnedWrite(writeText)
  const run = async (write: () => Promise<unknown>, success: string, after?: () => void) => {
    if (pending) return false
    setPending(true)
    setOutcome(undefined)
    try {
      await owned.run(write)
      setOutcome({ tone: 'good', text: success })
      after?.()
      return true
    } catch (error) {
      const stale = code(error) === 'conflict'
      setOutcome({ tone: stale ? 'warn' : 'danger', stale: stale || undefined, text: writeText(error) })
      return false
    } finally {
      setPending(false)
    }
  }
  // Focus the report once it shows its text: an empty report is hidden and cannot take focus (WebKit).
  useEffect(() => { if (outcome) line.current?.focus({ preventScroll: true }) }, [outcome])
  const report = <p ref={line} tabIndex={-1} role={outcome?.tone === 'good' ? 'status' : undefined}
    className={`m-0 flex min-h-target-pointer flex-wrap items-center gap-x-3 gap-y-1 px-gutter font-mono text-xs outline-none focus-visible:focus-indicator empty:hidden ${
      outcome?.tone === 'danger' ? 'text-danger' : outcome?.tone === 'warn' ? 'text-orange' : 'text-muted'}`}>
    {outcome && <span className="min-w-0 wrap-anywhere">{outcome.text}</span>}
    {outcome?.stale && <Button onClick={() => { home(); setOutcome(undefined); owned.clear(); reread() }}>read again</Button>}
  </p>
  return { pending, run, report, clear: () => { setOutcome(undefined); owned.clear() } }
}

// Rules are one `field: pattern` per line; a field path has no colon, so the first colon splits.
const formatRules = (rules: Record<string, string>) => Object.entries(rules).map(([field, pattern]) => `${field}: ${pattern}`).join('\n')
function parseRules(value: string, what: string) {
  const rules: Record<string, string> = {}
  for (const line of value.split('\n').map((row) => row.trim()).filter(Boolean)) {
    const at = line.indexOf(':')
    const field = line.slice(0, at).trim()
    const pattern = line.slice(at + 1).trim()
    if (at < 1 || !pattern) throw new Error(`${what}: write each rule as "field: pattern" (${line.slice(0, 40)})`)
    if (field in rules) throw new Error(`${what}: ${field} is listed twice`)
    rules[field] = pattern
  }
  return rules
}

type Draft = { name: string; source: string; kinds: string; match: string; exclude: string; judged: boolean; question: string; threshold: string }
const draftOf = (watcher?: WatcherSpec, source = '', kind = ''): Draft => ({
  name: watcher?.name ?? '', source: watcher?.filter.source ?? source, kinds: watcher?.filter.kinds.join(', ') ?? kind,
  match: formatRules(watcher?.filter.match ?? {}), exclude: formatRules(watcher?.filter.exclude ?? {}),
  judged: !!watcher?.judge, question: watcher?.judge?.question ?? '', threshold: String(watcher?.judge?.threshold ?? 0.7),
})
const filterOf = (draft: Draft): WatcherFilter => ({
  source: draft.source.trim(), kinds: draft.kinds.split(/[\s,]+/).filter(Boolean),
  match: parseRules(draft.match, 'match'), exclude: parseRules(draft.exclude, 'exclude'),
})
const specOf = (draft: Draft): WatcherSpec => ({
  name: draft.name.trim(), filter: filterOf(draft),
  judge: draft.judged ? { question: draft.question.trim(), threshold: Number(draft.threshold) } : null,
})

function Field({ label: name, hint, children }: { label: string; hint?: string; children: (id: string, hintId?: string) => ReactNode }) {
  const id = useId()
  const hintId = hint ? `${id}-hint` : undefined
  return <div className="grid min-w-0 gap-1.5">
    <label className={fieldLabel} htmlFor={id}>{name}</label>
    {children(id, hintId)}
    {hint && <p id={hintId} className="m-0 text-2xs text-muted wrap-anywhere">{hint}</p>}
  </div>
}

function DryRunResult({ result }: { result: DryRun }) {
  // A new result shows below the form's buttons: bring its first line into view.
  const box = useRef<HTMLDivElement>(null)
  useEffect(() => { void box.current?.scrollIntoView({ block: 'nearest' }) }, [result])
  return <div ref={box} className="grid gap-1" role="status">
    <p className="m-0 font-mono text-xs">matched {result.matched.length} of the last {result.checked} events{result.matched.length ? ':' : '.'}</p>
    {!!result.matched.length && <ul className="m-0 list-none p-0">{result.matched.map((event) => <li key={event.id} className="odd:bg-stripe">
      <Link to={`/activity?id=${event.id}`} className={`${rowLink} px-2!`}>
        <span className="min-w-0 font-mono text-sm wrap-anywhere">{event.title || `untitled event ${event.id}`}</span>
        <span className="font-mono text-2xs text-muted">{event.kind && kindLabel(event.kind)}{event.kind && event.occurred_at && ' · '}{event.occurred_at && <Ago iso={event.occurred_at} />}</span>
      </Link></li>)}</ul>}
  </div>
}

// A textarea as tall as its text, up to 20 lines; then it scrolls.
const fit = (area: HTMLTextAreaElement) => {
  area.style.height = 'auto'
  area.style.height = `${Math.min(area.scrollHeight + 2, parseFloat(getComputedStyle(area).lineHeight) * 20)}px`
}
const grow = (area: HTMLTextAreaElement | null) => { if (area) fit(area) }
const growing = (event: FormEvent<HTMLTextAreaElement>) => fit(event.currentTarget)

// One of two labels in one grid cell: the button is as wide as the longer, whichever shows.
function Steady({ label: idle, busy, on }: { label: string; busy: string; on: boolean }) {
  return <span className="inline-grid">
    <span className={`[grid-area:1/1] ${on ? 'invisible' : ''}`}>{idle}</span>
    <span className={`[grid-area:1/1] ${on ? '' : 'invisible'}`}>{busy}</span>
  </span>
}

// Create or edit. Save is the store's write; "test" runs the filter (never the judge) over the last 50 events.
function WatcherForm({ watcher, source, kind, onSaved, onCancel }: {
  watcher?: Watcher; source?: string; kind?: string; onSaved: (saved: Watcher) => void; onCancel: () => void
}) {
  const [draft, setDraft] = useState(() => draftOf(watcher, source, kind))
  const [error, setError] = useState('')
  const [busy, setBusy] = useState<'save' | 'test'>()
  const [dry, setDry] = useState<DryRun>()
  const errorId = useId()
  // The save or test's outcome (and a draft the form refused before sending) on the surface's alert.
  const writes = useOwnedWrite(() => false, { outcome: error })
  const set = (key: keyof Draft) => (event: { currentTarget: { value: string } }) => {
    const value = event.currentTarget.value
    setDraft((current) => ({ ...current, [key]: value }))
  }
  // The error line keeps its text (and its height) until the reply: a press must not move the buttons under the pointer.
  const run = async (kind: 'save' | 'test') => {
    if (busy) return
    let spec: WatcherSpec
    try { spec = specOf(draft) } catch (cause) { setError((cause as Error).message); return }
    setBusy(kind)
    // A test replaces the earlier result; a failed one leaves none.
    if (kind === 'test') setDry(undefined)
    try {
      if (kind === 'test') setDry(await writes.run(() => testWatcher(spec.filter)))
      else onSaved(await writes.run(() => watcher ? replaceWatcher(watcher.id, watcher.version, spec) : createWatcher(spec)))
      setError('')
    } catch (cause) {
      setError(code(cause) === 'conflict' ? 'the watcher changed since this form opened. nothing was saved; cancel and read it again.'
        : failure(cause, kind === 'test' ? 'the test did not run.' : 'the save is not confirmed. read the watchers again before retrying.'))
    } finally { setBusy(undefined) }
  }
  const submit = (event: FormEvent) => { event.preventDefault(); void run('save') }
  const titleId = useId()
  return <form className="grid max-w-reading gap-4 px-gutter py-3" onSubmit={submit} aria-labelledby={titleId}>
    <h3 id={titleId} className="m-0 font-mono text-sm font-medium">{watcher ? `edit ${watcher.name}` : 'new watcher'}</h3>
    <Field label="name" hint="lowercase letters, digits, and hyphens.">{(id, hint) =>
      <Input id={id} aria-describedby={hint} className={inputBox} required maxLength={64} pattern="[a-z0-9][a-z0-9\-]*" autoComplete="off" autoCapitalize="none" spellCheck={false}
        value={draft.name} onChange={set('name')} autoFocus />}</Field>
    <Field label="source" hint="the activity source, for example github, schedule, or email.">{(id, hint) =>
      <Input id={id} aria-describedby={hint} className={inputBox} required maxLength={32} autoComplete="off" autoCapitalize="none" spellCheck={false}
        value={draft.source} onChange={set('source')} />}</Field>
    <Field label="kinds" hint="comma separated. empty matches every kind of the source.">{(id, hint) =>
      <Input id={id} aria-describedby={hint} className={inputBox} autoComplete="off" autoCapitalize="none" spellCheck={false} value={draft.kinds} onChange={set('kinds')} />}</Field>
    <Field label="match" hint="one rule per line: field: regex. field is title, kind, url, actor, ... or extra.<key>. every rule must match.">{(id, hint) =>
      <textarea id={id} aria-describedby={hint} data-primitive="" className={areaStyle} rows={3} spellCheck={false} placeholder="title: (?i)deploy"
        ref={grow} value={draft.match} onChange={set('match')} onInput={growing} />}</Field>
    <Field label="exclude" hint="same form. an event that matches any rule here is skipped.">{(id, hint) =>
      <textarea id={id} aria-describedby={hint} data-primitive="" className={areaStyle} rows={2} spellCheck={false} placeholder="actor: (?i)bot"
        ref={grow} value={draft.exclude} onChange={set('exclude')} onInput={growing} />}</Field>
    <div className="grid gap-2">
      <Checkbox checked={draft.judged} onCheckedChange={(judged) => setDraft((current) => ({ ...current, judged }))}
        label="ask a judge about each filtered event" />
      {draft.judged && <>
        <Field label="judge question" hint="a yes or no question. the judge reads the event's source, kind, title, and extra.">{(id, hint) =>
          <textarea id={id} aria-describedby={hint} data-primitive="" className={areaStyle} rows={3} required maxLength={1000}
            ref={grow} value={draft.question} onChange={set('question')} onInput={growing} />}</Field>
        <Field label="threshold" hint="0 to 1: the lowest probability of yes that hands the event to the agent.">{(id, hint) =>
          <Input id={id} aria-describedby={hint} type="number" inputMode="decimal" required min={0} max={1} step={0.05} className={`${inputBox} w-32`}
            value={draft.threshold} onChange={set('threshold')} />}</Field>
      </>}
    </div>
    <p id={errorId} className="m-0 text-2xs text-danger empty:hidden wrap-anywhere">{error}</p>
    <div className="flex flex-wrap items-center gap-2">
      {/* Busy labels keep their button's width (a grid stack of both labels), so the row does not move. */}
      <Button type="submit" className="primary" busy={busy === 'save'} aria-describedby={error ? errorId : undefined}><Steady label={watcher ? 'save' : 'create watcher'} busy="saving…" on={busy === 'save'} /></Button>
      <Button busy={busy === 'test'} onClick={() => void run('test')}><Steady label="test on the last 50 events" busy="testing…" on={busy === 'test'} /></Button>
      {/* A pending save finishes before the form can close. */}
      <Button className="ghost" busy={busy === 'save'} onClick={() => onCancel()}>cancel</Button>
    </div>
    {dry && <DryRunResult result={dry} />}
  </form>
}

function Rules({ rules }: { rules: Record<string, string> }) {
  const rows = Object.entries(rules)
  if (!rows.length) return <span className="text-muted">none</span>
  return <ul className="m-0 grid list-none gap-0.5 p-0">{rows.map(([field, pattern]) =>
    <li key={field} className="wrap-anywhere"><span className="text-muted">{field}:</span> {pattern}</li>)}</ul>
}

function judgeText(judge: WatchHit['judge']) {
  if (!judge) return null
  if (typeof judge.error === 'string') return `judge: ${judge.error}`
  return typeof judge.probability === 'number' ? `judge ${judge.probability.toFixed(2)}` : null
}

// Whether the agent texted in the hit's turn: the trace's last step.
function texted(messages: HitMessage[]) {
  if (!messages.length) return 'not texted'
  const sent = messages.filter((message) => message.acknowledged_at).length
  const count = messages.length === 1 ? 'a message' : `${messages.length} messages`
  return sent === messages.length ? `texted ${count}` : `texted ${count} (${messages.length - sent} not yet accepted by the phone line)`
}

// What the trace link names: the event's title and kind when the hit kept them (older hits did not).
function eventName(hit: WatchHit) {
  if (hit.outcome === 'gap') return `missing events before ${hit.activity_id}`
  const kind = hit.kind ? kindLabel(hit.kind) : ''
  return hit.title ? `${hit.title}${kind ? ` · ${kind}` : ''}` : `${kind || 'activity'} event ${hit.activity_id}`
}

function HitRow({ hit, version, onTrace }: { hit: WatchHit; version: number; onTrace: () => void }) {
  const judge = judgeText(hit.judge)
  return <li className="grid gap-1 px-gutter py-2 odd:bg-stripe" data-hit={hit.id}>
    <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 font-mono text-2xs text-muted">
      <StatusBadge tone={outcomeTone[hit.outcome]}>{outcomeName[hit.outcome] ?? label(hit.outcome)}</StatusBadge>
      <Ago iso={hit.created_at} />
      {hit.watcher_version !== version && <span>at watcher v{hit.watcher_version}</span>}
      {judge && <span className="min-w-0 wrap-anywhere">{judge}</span>}
    </div>
    <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-0.5 font-mono text-xs">
      <Link to={`/activity?id=${hit.activity_id}`} onClick={onTrace} className="inline-flex min-h-target-pointer min-w-0 items-center text-fg wrap-anywhere underline decoration-line-strong underline-offset-[.2em] outline-none hover:decoration-current focus-visible:focus-indicator pointer-coarse:min-h-target-coarse">
        {eventName(hit)}</Link>
      {/* The transcript has no per-event anchor to link to yet. */}
      {hit.main_event_id && <span className="text-muted">handed to the agent</span>}
      {hit.main_event_id && hit.messages && <span className="min-w-0 text-muted wrap-anywhere">{texted(hit.messages)}</span>}
    </div>
    {hit.detail && <p className="m-0 text-2xs text-muted wrap-anywhere">{hit.detail}</p>}
  </li>
}

// A trace link leaves the view. Its place (how many hits were shown, the scroll, the hit) is kept by history entry key,
// which Back restores: the detail reads that many hits again (at most 200, the server's page cap) and lands there.
type Place = { watcher: number; count: number; scroll: number; hit: number }
const places = new Map<string, Place>()

function Hits({ id, name, version, attempt }: { id: number; name: string; version: number; attempt: number }) {
  const location = useLocation()
  const [place] = useState(() => { const saved = places.get(location.key); return saved?.watcher === id ? saved : undefined })
  const [pages, setPages] = useState<WatchHit[][]>([])
  const [next, setNext] = useState<number | null>(null)
  const [more, setMore] = useState<'loading' | 'failed'>()
  const list = useRef<HTMLOListElement>(null)
  // The first hit of the last older page, when the button that loaded it is gone: it takes focus.
  const landing = useRef<number>(undefined)
  // A re-read keeps the shown hits until the new first page is in.
  const heading = useRef<HTMLHeadingElement>(null)
  const { value, latest, error } = useOwnedValue((signal) =>
    readWatchHits(id, null, signal, attempt ? 50 : Math.min(200, Math.max(50, place?.count ?? 0))), `${id}-${attempt}`,
  () => 'cannot load the hits.', { land: () => heading.current?.focus({ preventScroll: true }) })
  useEffect(() => { if (value) { setPages([]); setNext(value.next_before) } }, [value])
  const restored = useRef(false)
  useEffect(() => {
    if (!value || !place || restored.current) return
    restored.current = true
    const region = list.current?.closest<HTMLElement>('[role="region"]')
    if (region) region.scrollTop = place.scroll
    list.current?.querySelector<HTMLElement>(`[data-hit="${place.hit}"] a`)?.focus({ preventScroll: true })
  }, [value])
  useEffect(() => {
    if (landing.current === undefined) return
    list.current?.querySelector<HTMLElement>(`[data-hit="${landing.current}"] a`)?.focus()
    landing.current = undefined
  }, [pages])
  // An older page: a failure goes to the surface's alert; its retry reads the same page (the cursor stays) again.
  const olderRead = useOwnedRead<{ hits: WatchHit[]; next_before: number | null }>(() => more === 'failed' && 'cannot load older hits.')
  const older = () => {
    if (!next || more === 'loading') return
    setMore('loading')
    const cursor = next
    void olderRead.run((signal) => readWatchHits(id, cursor, signal), { value: (page) => {
      if (!page.next_before && page.hits.length) landing.current = page.hits[0].id
      setPages((shown) => [...shown, page.hits])
      setNext(page.next_before)
      setMore(undefined)
    }, error: () => setMore('failed') })
  }
  const title = <h4 ref={heading} tabIndex={-1} className="m-0 bg-toolbar px-gutter py-1.5 font-mono text-sm font-medium outline-none focus-visible:focus-indicator focus-visible:outline-offset-[-2px]">
    hits <span className="font-normal text-muted">newest first</span></h4>
  if (error) return title
  const shown = value ?? latest
  if (!shown) return <>{title}<p className="m-0 px-gutter py-2 text-xs text-muted">loading hits…</p></>
  const hits = [shown.hits, ...pages].flat()
  if (!hits.length) return <>{title}<p className="m-0 px-gutter py-2 text-xs text-muted">no hits yet.</p></>
  const remember = (hit: number) => {
    const region = list.current?.closest<HTMLElement>('[role="region"]')
    places.set(location.key, { watcher: id, count: hits.length, scroll: region?.scrollTop ?? 0, hit })
  }
  return <>
    {title}
    <ol ref={list} className="m-0 list-none p-0">{hits.map((hit) => <HitRow key={hit.id} hit={hit} version={version} onTrace={() => remember(hit.id)} />)}</ol>
    {next && <div className="px-gutter py-2"><Button busy={more === 'loading'} aria-label={`older hits of ${name}`} onClick={older}>
      {more === 'loading' ? 'loading…' : 'older hits'}</Button></div>}
  </>
}

function Detail({ id, onBack }: { id: number; onBack: (notice?: string) => void }) {
  const [attempt, setAttempt] = useState(0)
  const reread = () => setAttempt((n) => n + 1)
  const heading = useRef<HTMLHeadingElement>(null)
  const home = () => heading.current?.focus({ preventScroll: true })
  const { value, error } = useOwnedValue<Watcher>((signal) => readWatcher(id, signal), `${id}-${attempt}`,
    () => 'cannot load this watcher. it may be deleted.', { land: home })
  const [shown, setShown] = useState<Watcher>()
  const [editing, setEditing] = useState(false)
  const [confirming, setConfirming] = useState(false)
  // The confirm step replaces the delete button: focus moves to `confirm delete`, and back to `delete` on `keep it`.
  const confirm = useRef<HTMLButtonElement>(null)
  const deleter = useRef<HTMLButtonElement>(null)
  const editor = useRef<HTMLButtonElement>(null)
  const keep = () => { setConfirming(false); requestAnimationFrame(() => deleter.current?.focus()) }
  useEffect(() => { if (confirming) confirm.current?.focus() }, [confirming])
  const write = useOwnedChange(reread, home)
  // A re-read keeps showing the watcher until the new read is in.
  useEffect(() => { if (value) setShown(value) }, [value])
  usePanelLanding(home)
  const watcher = shown ?? value
  const bar = <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 bg-toolbar px-gutter py-2">
    <Button onClick={() => onBack()}>back to watchers</Button>
    <h3 ref={heading} tabIndex={-1} className="m-0 min-w-0 flex-1 font-mono text-base/[21px] font-normal wrap-anywhere outline-none focus-visible:focus-indicator focus-visible:outline-offset-3 max-[700px]:order-last max-[700px]:basis-full">
      {watcher?.name ?? 'watcher'}</h3>
  </div>
  if (error) return bar
  if (!watcher) return <>{bar}<StateMessage message="loading the watcher…" /></>
  const toggle = () => void write.run(() => pauseWatcher(watcher.id, watcher.version, watcher.enabled).then(setShown),
    watcher.enabled ? 'paused. it skips new events until you resume it.' : 'resumed. it reads new events again.')
  const remove = () => void write.run(() => deleteWatcher(watcher.id, watcher.version), 'deleted.',
    () => onBack(`${watcher.name} deleted. its hits stay as its trace.`))
  return <>
    {bar}
    {write.report}
    <div className="min-h-0 flex-1 overflow-y-auto" role="region" aria-label={`watcher ${watcher.name}`} tabIndex={0}>
      {editing ? <WatcherForm watcher={watcher} onCancel={() => { setEditing(false); requestAnimationFrame(() => editor.current?.focus()) }} onSaved={(saved) => {
        setShown(saved); setEditing(false); write.clear()
        requestAnimationFrame(home)
      }} /> : <div className="grid gap-3 px-gutter py-3">
        {!watcher.enabled && <div className="flex min-w-0 font-mono text-2xs"><StatusBadge tone="warn">paused</StatusBadge></div>}
        <dl className="m-0 grid grid-cols-[max-content_minmax(0,1fr)] gap-x-4 gap-y-1.5 font-mono text-xs max-[700px]:grid-cols-[minmax(0,1fr)] [&_dt]:text-muted max-[700px]:[&_dd+dt]:mt-1.5">
          <dt>source</dt><dd className="m-0 wrap-anywhere">{watcher.filter.source}</dd>
          <dt>kinds</dt><dd className="m-0 wrap-anywhere">{watcher.filter.kinds.join(', ') || <span className="text-muted">any</span>}</dd>
          <dt>match</dt><dd className="m-0"><Rules rules={watcher.filter.match} /></dd>
          <dt>exclude</dt><dd className="m-0"><Rules rules={watcher.filter.exclude} /></dd>
          <dt>judge</dt><dd className="m-0 wrap-anywhere">{watcher.judge
            ? <>{watcher.judge.question} <span className="text-muted">(threshold {watcher.judge.threshold})</span></>
            : <span className="text-muted">none: every filtered event is a hit</span>}</dd>
        </dl>
        {/* Escape leaves the delete confirm the way `keep it` does. */}
        <div className="flex flex-wrap items-center gap-1" onKeyDown={(event) => {
          if (confirming && event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); keep() }
        }}>
          <Button ref={editor} aria-label={`edit ${watcher.name}`} onClick={() => { setConfirming(false); write.clear(); setEditing(true) }}>edit</Button>
          <Button busy={write.pending} aria-label={`${watcher.enabled ? 'pause' : 'resume'} ${watcher.name}`} onClick={toggle}>{watcher.enabled ? 'pause' : 'resume'}</Button>
          {confirming ? <>
            <Button ref={confirm} className="danger" busy={write.pending} aria-label={`confirm delete of ${watcher.name}`} onClick={remove}>confirm delete</Button>
            <Button className="ghost" aria-label={`keep ${watcher.name}`} onClick={keep}>keep it</Button>
          </> : <Button ref={deleter} className="danger" aria-label={`delete ${watcher.name}`} onClick={() => setConfirming(true)}>delete</Button>}
        </div>
      </div>}
      <AgentDetails className="px-gutter">
        <span>by {watcher.created_by} · version {watcher.version} · updated <Ago iso={watcher.updated_at} /></span>
      </AgentDetails>
      <Hits id={watcher.id} name={watcher.name} version={watcher.version} attempt={attempt} />
    </div>
  </>
}

// `returnTo`: the row a closed detail opened from takes focus once the list is read again (else the panel title).
function WatcherList({ source, kind, attempt, returnTo, home }: {
  source: string; kind: string; attempt: number; returnTo: () => HTMLElement | null; home: () => void
}) {
  // A re-read keeps the shown rows (and the scroll) until the new list is in.
  const { value, latest: rows, error } = useOwnedValue<WatcherRow[]>(readWatchers, `list-${attempt}`, () => 'cannot load watchers.', { land: home })
  useEffect(() => { if (value || error) returnTo()?.focus() }, [value, error])
  const shown = rows?.filter((row) => (!source || row.filter.source === source)
    && (!kind || !row.filter.kinds.length || row.filter.kinds.includes(kind)))
  const scope = [source, kind].filter(Boolean).join(' · ')
  return <div className="min-h-0 flex-1 overflow-y-auto" role="region" aria-label="watchers" tabIndex={0}>
    {scope && <p className="m-0 flex flex-wrap items-center gap-x-3 px-gutter py-2 font-mono text-xs text-muted">
      <span className="wrap-anywhere">watchers for {scope}</span>
      <Link to={panel()} replace className={`${linkButton} ghost`} onClick={() => requestAnimationFrame(home)}>show all</Link></p>}
    {error ? null
      : !shown ? <StateMessage message="loading watchers…" />
      : !shown.length ? <StateMessage message={scope ? `no watcher reads ${scope} yet.` : 'no watchers yet. create one, or ask the agent to watch something.'} />
      : <ol className="m-0 list-none p-0">{shown.map((row) => <li key={row.id} className="odd:bg-stripe">
        <Link to={panel({ watchers: String(row.id) })} data-watcher={row.id} className={rowLink}>
          <span className="flex min-w-0 flex-wrap items-baseline gap-x-2 gap-y-1">
            <span className="min-w-0 font-mono text-sm wrap-anywhere">{row.name}</span>
            {!row.enabled && <StatusBadge tone="warn">paused</StatusBadge>}
          </span>
          <span className="flex min-w-0 flex-wrap gap-x-[1.5ch] font-mono text-2xs text-muted tabular-nums">
            <span className="wrap-anywhere">{row.filter.source}{row.filter.kinds.length ? ` · ${row.filter.kinds.join(', ')}` : ''}</span>
            {row.last_hit_at && <span>last hit <Ago iso={row.last_hit_at} /></span>}
          </span>
        </Link></li>)}</ol>}
  </div>
}

export function AgentWatchers({ onClose }: { onClose: () => void }) {
  const params = useUrlParams()
  const navigate = useNavigate()
  const open = params.get('watchers') ?? ''
  const source = params.get('source') ?? ''
  const kind = params.get('kind') ?? ''
  const id = /^[1-9]\d{0,15}$/.test(open) ? Number(open) : null
  const creating = open === 'new'
  const [attempt, setAttempt] = useState(0)
  // What a closed detail or form returns focus to: its row, else the panel title. Nothing on the first open.
  const opener = useRef<number | 'title' | 'notice'>(undefined)
  const heading = useRef<HTMLHeadingElement>(null)
  // A deep link to the form leaves focus on its first field.
  usePanelLanding(() => { if (!creating) heading.current?.focus({ preventScroll: true }) })
  useEffect(() => { if (id || creating) { opener.current = id ?? 'title'; setNotice('') } }, [id, creating])
  const returnTo = () => {
    const target = opener.current
    opener.current = undefined
    if (target === undefined) return null
    if (target === 'notice') return noticeLine.current
    return (target !== 'title' && document.querySelector<HTMLAnchorElement>(`[data-watcher="${target}"]`)) || heading.current
  }
  // A delete reports on the list it returns to; the report takes focus once the list is read.
  const [notice, setNotice] = useState('')
  const noticeLine = useRef<HTMLParagraphElement>(null)
  const back = (message = '') => {
    if (message) opener.current = 'notice'
    setNotice(message); setAttempt((n) => n + 1); navigate(panel(), { replace: true })
  }
  const scoped = Object.fromEntries(Object.entries({ source, kind }).filter(([, value]) => value))
  return <section className="flex min-h-0 flex-1 flex-col" aria-labelledby="agent-watchers-title">
    <div className={`flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-1 bg-toolbar px-gutter py-2 ${id ? 'hidden' : ''}`}>
      <h2 id="agent-watchers-title" ref={heading} tabIndex={-1} className="m-0 font-mono text-base/[21px] font-normal outline-none focus-visible:focus-indicator focus-visible:outline-offset-3">
        watchers</h2>
      <div className="flex flex-wrap items-center gap-1">
        {creating ? <Button onClick={() => back()}>back to watchers</Button>
          : <Link to={panel({ watchers: 'new', ...scoped })} className={linkButton}>new watcher</Link>}
        <Button onClick={() => onClose()}>back to main agent</Button>
      </div>
    </div>
    {id ? <Detail key={id} id={id} onBack={back} />
      : creating ? <div className="min-h-0 flex-1 overflow-y-auto" role="region" aria-label="new watcher" tabIndex={-1}>
        <WatcherForm source={source} kind={kind} onCancel={() => back()}
          onSaved={(saved) => navigate(panel({ watchers: String(saved.id) }), { replace: true })} />
      </div>
      : <>{notice && <p ref={noticeLine} tabIndex={-1} role="status" className="m-0 flex min-h-target-pointer items-center px-gutter font-mono text-xs text-muted outline-none wrap-anywhere focus-visible:focus-indicator">
        {notice}</p>}<WatcherList source={source} kind={kind} attempt={attempt} returnTo={returnTo} home={() => heading.current?.focus({ preventScroll: true })} /></>}
  </section>
}
