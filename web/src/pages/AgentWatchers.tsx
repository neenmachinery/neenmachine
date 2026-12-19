// NM-260: watchers, the agent's stored filters over the activity stream. A hit is handed to the main agent as an event;
// the agent decides whether to text. Every operator write is a compare-and-set on the version this view read.
import { type FormEvent, type ReactNode, useEffect, useId, useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router'
import { Ago } from '../Time'
import { Button, Checkbox, Input, Note, StateMessage, StatusBadge, buttonStyle } from '../ui'
import { useUrlParams } from '../urlParams'
import { useRead } from './AgentHistory'
import {
  createWatcher, deleteWatcher, type DryRun, type HitMessage, MainRefusal, pauseWatcher, readWatcher, readWatchers, readWatchHits, replaceWatcher,
  testWatcher, type WatchHit, type Watcher, type WatcherFilter, type WatcherRow, type WatcherSpec,
} from './agentMainApi'

const panel = (params: Record<string, string> = {}) => `/agent?${new URLSearchParams({ watchers: '', ...params })}`
// The refusal sentence the server wrote for a typed refusal, in the view's lowercase; else a generic one (a raw HTTP
// error has no code).
const failure = (error: unknown, fallback: string) => error instanceof MainRefusal && error.code
  ? error.message.charAt(0).toLowerCase() + error.message.slice(1) : fallback
const code = (error: unknown) => error instanceof MainRefusal ? error.code : ''
const outcomeTone = { delivered: 'good', refused_admission: 'warn', delivery_failed: 'bad', judge_unavailable: 'warn', judge_rejected: 'neutral', gap: 'bad' } as const
const label = (value: string) => value.replace(/_/g, ' ')
const fieldLabel = 'font-mono text-2xs font-medium text-muted'
const areaStyle = 'input box-border w-full min-h-(--spacing-target-coarse) resize-y rounded-control border border-line-control bg-canvas p-[8px] font-mono text-base text-fg placeholder:text-muted [@media(max-width:700px)]:text-input-touch pointer-coarse:text-input-touch focus-visible:[outline:var(--focus-ring-width)_solid_var(--color-fg)] focus-visible:outline-offset-(--focus-ring-offset)'
// Inputs take the textareas' border: one look for every field of the form.
const inputBox = 'border! border-line-control bg-canvas!'
const linkButton = `button ${buttonStyle} h-target-pointer min-h-target-pointer pointer-coarse:h-target-coarse pointer-coarse:min-h-target-coarse max-[700px]:h-target-coarse max-[700px]:min-h-target-coarse`
const rowLink = 'grid min-w-0 grid-cols-[minmax(0,1fr)] min-h-[47px] gap-1 px-gutter py-2 text-fg no-underline outline-none focus-visible:focus-indicator focus-visible:outline-offset-[-2px] hover:bg-hover pointer-coarse:min-h-target-coarse'

// One report line for the last write: what happened, and for a stale view, the way to read it again.
// `read again` replaces itself, so `home` names where focus goes instead.
function useWrite(reread: () => void, home: () => void) {
  const [pending, setPending] = useState(false)
  const [outcome, setOutcome] = useState<{ tone: 'good' | 'warn' | 'danger'; text: string; stale?: true }>()
  const line = useRef<HTMLParagraphElement>(null)
  const run = async (write: () => Promise<unknown>, success: string, after?: () => void) => {
    if (pending) return false
    setPending(true)
    setOutcome(undefined)
    try {
      await write()
      setOutcome({ tone: 'good', text: success })
      after?.()
      return true
    } catch (error) {
      const stale = code(error) === 'conflict'
      setOutcome({ tone: stale ? 'warn' : 'danger', stale: stale || undefined,
        text: stale ? 'the watcher changed since this view read it. nothing was changed; read it again, then retry.'
          : failure(error, 'the change is not confirmed. read the watcher again before retrying.') })
      return false
    } finally {
      setPending(false)
    }
  }
  // Focus the report once it shows its text: an empty report is hidden and cannot take focus (WebKit).
  useEffect(() => { if (outcome) line.current?.focus({ preventScroll: true }) }, [outcome])
  const report = <p ref={line} tabIndex={-1} role={outcome?.tone === 'danger' ? 'alert' : 'status'}
    className={`m-0 flex min-h-target-pointer flex-wrap items-center gap-x-3 gap-y-1 px-gutter font-mono text-xs outline-none focus-visible:focus-indicator empty:hidden ${
      outcome?.tone === 'danger' ? 'text-danger' : outcome?.tone === 'warn' ? 'text-orange' : 'text-muted'}`}>
    {outcome && <span className="min-w-0 wrap-anywhere">{outcome.text}</span>}
    {outcome?.stale && <Button onClick={() => { home(); setOutcome(undefined); reread() }}>read again</Button>}
  </p>
  return { pending, run, report, clear: () => setOutcome(undefined) }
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
        <span className="min-w-0 font-mono text-sm wrap-anywhere">{event.title || `event ${event.id}`}</span>
        <span className="font-mono text-2xs text-muted">{event.kind}{event.occurred_at && <> · <Ago iso={event.occurred_at} /></>}</span>
      </Link></li>)}</ul>}
  </div>
}

// Create or edit. Save is the store's write; "test" runs the filter (never the judge) over the last 50 events.
function WatcherForm({ watcher, source, kind, onSaved, onCancel }: {
  watcher?: Watcher; source?: string; kind?: string; onSaved: (saved: Watcher) => void; onCancel: () => void
}) {
  const [draft, setDraft] = useState(() => draftOf(watcher, source, kind))
  const [error, setError] = useState('')
  const [busy, setBusy] = useState<'save' | 'test'>()
  const [dry, setDry] = useState<DryRun>()
  const set = (key: keyof Draft) => (event: { currentTarget: { value: string } }) => {
    const value = event.currentTarget.value
    setDraft((current) => ({ ...current, [key]: value }))
  }
  const run = async (kind: 'save' | 'test') => {
    if (busy) return
    setError('')
    let spec: WatcherSpec
    try { spec = specOf(draft) } catch (cause) { setError((cause as Error).message); return }
    setBusy(kind)
    try {
      if (kind === 'test') setDry(await testWatcher(spec.filter))
      else onSaved(await (watcher ? replaceWatcher(watcher.id, watcher.version, spec) : createWatcher(spec)))
    } catch (cause) {
      setError(code(cause) === 'conflict' ? 'the watcher changed since this form opened. nothing was saved; cancel and read it again.'
        : failure(cause, kind === 'test' ? 'the test did not run.' : 'the save is not confirmed. read the watchers again before retrying.'))
    } finally { setBusy(undefined) }
  }
  const submit = (event: FormEvent) => { event.preventDefault(); void run('save') }
  return <form className="grid max-w-reading gap-4 px-gutter py-3" onSubmit={submit} aria-label={watcher ? `edit ${watcher.name}` : 'new watcher'}>
    <Field label="name" hint="lowercase letters, digits, and hyphens.">{(id, hint) =>
      <Input id={id} aria-describedby={hint} className={inputBox} required maxLength={64} pattern="[a-z0-9][a-z0-9\-]*" autoComplete="off" autoCapitalize="none" spellCheck={false}
        value={draft.name} onChange={set('name')} autoFocus={!watcher} />}</Field>
    <Field label="source" hint="the activity source, for example github, schedule, or email.">{(id, hint) =>
      <Input id={id} aria-describedby={hint} className={inputBox} required maxLength={32} autoComplete="off" autoCapitalize="none" spellCheck={false}
        value={draft.source} onChange={set('source')} />}</Field>
    <Field label="kinds" hint="comma separated. empty matches every kind of the source.">{(id, hint) =>
      <Input id={id} aria-describedby={hint} className={inputBox} autoComplete="off" autoCapitalize="none" spellCheck={false} value={draft.kinds} onChange={set('kinds')} />}</Field>
    <Field label="match" hint="one rule per line: field: regex. field is title, kind, url, actor, ... or extra.<key>. every rule must match.">{(id, hint) =>
      <textarea id={id} aria-describedby={hint} data-primitive="" className={areaStyle} rows={3} spellCheck={false} placeholder="title: (?i)deploy"
        value={draft.match} onChange={set('match')} />}</Field>
    <Field label="exclude" hint="same form. an event that matches any rule here is skipped.">{(id, hint) =>
      <textarea id={id} aria-describedby={hint} data-primitive="" className={areaStyle} rows={2} spellCheck={false} placeholder="actor: (?i)bot"
        value={draft.exclude} onChange={set('exclude')} />}</Field>
    <div className="grid gap-2">
      <Checkbox checked={draft.judged} onCheckedChange={(judged) => setDraft((current) => ({ ...current, judged }))}
        label="ask a judge about each filtered event" />
      {draft.judged && <>
        <Field label="judge question" hint="a yes or no question. the judge reads the event's source, kind, title, and extra.">{(id, hint) =>
          <textarea id={id} aria-describedby={hint} data-primitive="" className={areaStyle} rows={3} required maxLength={1000}
            value={draft.question} onChange={set('question')} />}</Field>
        <Field label="threshold" hint="0 to 1: the lowest probability of yes that hands the event to the agent.">{(id, hint) =>
          <Input id={id} aria-describedby={hint} type="number" inputMode="decimal" required min={0} max={1} step={0.05} className={`${inputBox} w-32`}
            value={draft.threshold} onChange={set('threshold')} />}</Field>
      </>}
    </div>
    <p className="m-0 text-2xs text-danger empty:hidden wrap-anywhere" role="alert">{error}</p>
    <div className="flex flex-wrap items-center gap-2">
      <Button type="submit" className="primary" busy={busy === 'save'}>{busy === 'save' ? 'saving…' : watcher ? 'save' : 'create watcher'}</Button>
      <Button busy={busy === 'test'} onClick={() => void run('test')}>{busy === 'test' ? 'testing…' : 'test on the last 50 events'}</Button>
      <Button className="ghost" onClick={onCancel}>cancel</Button>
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

function HitRow({ hit }: { hit: WatchHit }) {
  const judge = judgeText(hit.judge)
  return <li className="grid gap-1 px-gutter py-2 odd:bg-stripe">
    <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 font-mono text-2xs text-muted">
      <StatusBadge tone={outcomeTone[hit.outcome]}>{label(hit.outcome)}</StatusBadge>
      <Ago iso={hit.created_at} />
      <span>version {hit.watcher_version}</span>
      {judge && <span className="min-w-0 wrap-anywhere">{judge}</span>}
    </div>
    <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-0.5 font-mono text-xs">
      <Link to={`/activity?id=${hit.activity_id}`} className="inline-flex min-h-target-pointer items-center text-fg underline decoration-line-strong underline-offset-[.2em] outline-none hover:decoration-current focus-visible:focus-indicator pointer-coarse:min-h-target-coarse">
        {hit.outcome === 'gap' ? `missing events before ${hit.activity_id}` : `activity event ${hit.activity_id}`}</Link>
      {/* The transcript has no per-event anchor to link to, so the event is named as text. */}
      {hit.main_event_id && <span className="min-w-0 text-muted wrap-anywhere">main thread event {hit.main_event_id}</span>}
      {hit.main_event_id && hit.messages && <span className="min-w-0 text-muted wrap-anywhere">{texted(hit.messages)}</span>}
    </div>
    {hit.detail && <p className="m-0 text-2xs text-muted wrap-anywhere">{hit.detail}</p>}
  </li>
}

function Hits({ id, name, attempt }: { id: number; name: string; attempt: number }) {
  const [pages, setPages] = useState<WatchHit[][]>([])
  const [next, setNext] = useState<number | null>(null)
  const [more, setMore] = useState<'loading' | 'failed'>()
  // A re-read keeps the shown hits until the new first page is in.
  const { value, latest, error, retry } = useRead((signal) => readWatchHits(id, null, signal), `${id}-${attempt}`)
  useEffect(() => { if (value) { setPages([]); setNext(value.next_before) } }, [value])
  const heading = useRef<HTMLHeadingElement>(null)
  const older = async () => {
    if (!next || more === 'loading') return
    setMore('loading')
    try {
      const page = await readWatchHits(id, next, new AbortController().signal)
      setPages((shown) => [...shown, page.hits])
      setNext(page.next_before)
      setMore(undefined)
    } catch { setMore('failed') }
  }
  const title = <h4 ref={heading} tabIndex={-1} className="m-0 bg-toolbar px-gutter py-1.5 font-mono text-sm font-medium outline-none focus-visible:focus-indicator focus-visible:outline-offset-[-2px]">
    hits <span className="font-normal text-muted">newest first</span></h4>
  if (error) return <>{title}<StateMessage role="alert" message="cannot load the hits." action={<Button aria-label={`retry the hits of ${name}`}
    onClick={() => { heading.current?.focus({ preventScroll: true }); retry() }}>retry</Button>} /></>
  const shown = value ?? latest
  if (!shown) return <>{title}<p className="m-0 px-gutter py-2 text-xs text-muted">loading hits…</p></>
  const hits = [shown.hits, ...pages].flat()
  if (!hits.length) return <>{title}<p className="m-0 px-gutter py-2 text-xs text-muted">no hits yet.</p></>
  return <>
    {title}
    <ol className="m-0 list-none p-0">{hits.map((hit) => <HitRow key={hit.id} hit={hit} />)}</ol>
    {next && <div className="px-gutter py-2"><Button busy={more === 'loading'} aria-label={more === 'failed' ? `retry the older hits of ${name}` : `older hits of ${name}`} onClick={() => void older()}>
      {more === 'failed' ? 'older hits failed to load. retry' : more === 'loading' ? 'loading…' : 'older hits'}</Button></div>}
  </>
}

function Detail({ id, onBack }: { id: number; onBack: (notice?: string) => void }) {
  const [attempt, setAttempt] = useState(0)
  const reread = () => setAttempt((n) => n + 1)
  const { value, error, retry } = useRead<Watcher>((signal) => readWatcher(id, signal), `${id}-${attempt}`)
  const [shown, setShown] = useState<Watcher>()
  const [editing, setEditing] = useState(false)
  const [confirming, setConfirming] = useState(false)
  // The confirm step replaces the delete button: focus moves to `confirm delete`, and back to `delete` on `keep it`.
  const confirm = useRef<HTMLButtonElement>(null)
  const deleter = useRef<HTMLButtonElement>(null)
  useEffect(() => { if (confirming) confirm.current?.focus() }, [confirming])
  const heading = useRef<HTMLHeadingElement>(null)
  const home = () => heading.current?.focus({ preventScroll: true })
  const write = useWrite(reread, home)
  // A re-read keeps showing the watcher until the new read is in.
  useEffect(() => { if (value) setShown(value) }, [value])
  useEffect(home, [])
  const watcher = shown ?? value
  const bar = <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 bg-toolbar px-gutter py-2">
    <Button onClick={() => onBack()}>back to watchers</Button>
    <h3 ref={heading} tabIndex={-1} className="m-0 min-w-0 flex-1 font-mono text-base/[21px] font-normal wrap-anywhere outline-none focus-visible:focus-indicator focus-visible:outline-offset-3 max-[700px]:order-last max-[700px]:basis-full">
      {watcher?.name ?? 'watcher'}</h3>
  </div>
  if (error) return <>{bar}<StateMessage role="alert" message="cannot load this watcher. it may be deleted."
    action={<Button onClick={() => { home(); retry() }}>retry</Button>} /></>
  if (!watcher) return <>{bar}<StateMessage message="loading the watcher…" /></>
  const toggle = () => void write.run(() => pauseWatcher(watcher.id, watcher.version, watcher.enabled).then(setShown),
    watcher.enabled ? 'paused. it skips new events until you resume it.' : 'resumed. it reads new events again.')
  const remove = () => void write.run(() => deleteWatcher(watcher.id, watcher.version), 'deleted.',
    () => onBack(`${watcher.name} deleted. its hits stay as its trace.`))
  return <>
    {bar}
    {write.report}
    <div className="min-h-0 flex-1 overflow-y-auto" role="region" aria-label={`watcher ${watcher.name}`} tabIndex={0}>
      {editing ? <WatcherForm watcher={watcher} onCancel={() => setEditing(false)} onSaved={(saved) => {
        setShown(saved); setEditing(false); write.clear()
        requestAnimationFrame(home)
      }} /> : <div className="grid gap-3 px-gutter py-3">
        <div className="flex min-w-0 flex-wrap items-center gap-2 font-mono text-2xs text-muted">
          <StatusBadge tone={watcher.enabled ? 'good' : 'warn'}>{watcher.enabled ? 'enabled' : 'paused'}</StatusBadge>
          <StatusBadge>{`made by ${watcher.created_by}`}</StatusBadge>
          <span>version {watcher.version}</span><span>updated <Ago iso={watcher.updated_at} /></span>
        </div>
        <dl className="m-0 grid grid-cols-[max-content_minmax(0,1fr)] gap-x-4 gap-y-1.5 font-mono text-xs max-[700px]:grid-cols-[minmax(0,1fr)] [&_dt]:text-muted max-[700px]:[&_dd+dt]:mt-1.5">
          <dt>source</dt><dd className="m-0 wrap-anywhere">{watcher.filter.source}</dd>
          <dt>kinds</dt><dd className="m-0 wrap-anywhere">{watcher.filter.kinds.join(', ') || <span className="text-muted">any</span>}</dd>
          <dt>match</dt><dd className="m-0"><Rules rules={watcher.filter.match} /></dd>
          <dt>exclude</dt><dd className="m-0"><Rules rules={watcher.filter.exclude} /></dd>
          <dt>judge</dt><dd className="m-0 wrap-anywhere">{watcher.judge
            ? <>{watcher.judge.question} <span className="text-muted">(threshold {watcher.judge.threshold})</span></>
            : <span className="text-muted">none: every filtered event is a hit</span>}</dd>
        </dl>
        <div className="flex flex-wrap items-center gap-1">
          <Button aria-label={`edit ${watcher.name}`} onClick={() => { setConfirming(false); write.clear(); setEditing(true) }}>edit</Button>
          <Button busy={write.pending} aria-label={`${watcher.enabled ? 'pause' : 'resume'} ${watcher.name}`} onClick={toggle}>{watcher.enabled ? 'pause' : 'resume'}</Button>
          {confirming ? <>
            <Button ref={confirm} className="danger" busy={write.pending} aria-label={`confirm delete of ${watcher.name}`} onClick={remove}>confirm delete</Button>
            <Button className="ghost" aria-label={`keep ${watcher.name}`} onClick={() => { setConfirming(false); requestAnimationFrame(() => deleter.current?.focus()) }}>keep it</Button>
          </> : <Button ref={deleter} className="danger" aria-label={`delete ${watcher.name}`} onClick={() => setConfirming(true)}>delete</Button>}
        </div>
      </div>}
      <Hits id={watcher.id} name={watcher.name} attempt={attempt} />
    </div>
  </>
}

// `returnTo`: the row a closed detail opened from takes focus once the list is read again (else the panel title).
function WatcherList({ source, kind, attempt, returnTo, home }: {
  source: string; kind: string; attempt: number; returnTo: () => HTMLElement | null; home: () => void
}) {
  // A re-read keeps the shown rows (and the scroll) until the new list is in.
  const { value, latest: rows, error, retry } = useRead<WatcherRow[]>(readWatchers, `list-${attempt}`)
  useEffect(() => { if (value || error) returnTo()?.focus() }, [value, error])
  const shown = rows?.filter((row) => (!source || row.filter.source === source)
    && (!kind || !row.filter.kinds.length || row.filter.kinds.includes(kind)))
  const scope = [source, kind].filter(Boolean).join(' · ')
  return <div className="min-h-0 flex-1 overflow-y-auto" role="region" aria-label="watchers" tabIndex={0}>
    <Note className="mx-gutter! my-3! max-w-none! text-xs!">a watcher reads new activity events. a hit is handed to the main agent as an event,
      and the agent decides whether to text you. a watcher never texts by itself.</Note>
    {scope && <p className="m-0 flex flex-wrap items-center gap-x-3 px-gutter pb-2 font-mono text-xs text-muted">
      <span className="wrap-anywhere">watchers for {scope}</span>
      <Link to={panel()} replace className={`${linkButton} ghost`}>show all</Link></p>}
    {error ? <StateMessage role="alert" message="cannot load watchers." action={<Button onClick={() => { home(); retry() }}>retry</Button>} />
      : !shown ? <StateMessage message="loading watchers…" />
      : !shown.length ? <StateMessage message={scope ? `no watcher reads ${scope} yet.` : 'no watchers yet. create one, or ask the agent to watch something.'} />
      : <ol className="m-0 list-none p-0">{shown.map((row) => <li key={row.id} className="odd:bg-stripe">
        <Link to={panel({ watchers: String(row.id) })} data-watcher={row.id} className={rowLink}>
          <span className="flex min-w-0 flex-wrap items-baseline gap-x-2 gap-y-1">
            <span className="min-w-0 font-mono text-sm wrap-anywhere">{row.name}</span>
            {!row.enabled && <StatusBadge tone="warn">paused</StatusBadge>}
            <StatusBadge>{row.created_by}</StatusBadge>
          </span>
          <span className="flex min-w-0 flex-wrap gap-x-[1.5ch] font-mono text-2xs text-muted tabular-nums">
            <span className="wrap-anywhere">{row.filter.source}{row.filter.kinds.length ? ` · ${row.filter.kinds.join(', ')}` : ''}</span>
            <span>{row.last_hit_at ? <>last hit <Ago iso={row.last_hit_at} /></> : 'no hits'}</span>
            <span>{row.hits_24h} in 24 h</span>
            {row.judge && <span>judged</span>}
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
  useEffect(() => { heading.current?.focus({ preventScroll: true }) }, [])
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
        {!creating && <Link to={panel({ watchers: 'new', ...scoped })} className={linkButton}>new watcher</Link>}
        <Button onClick={onClose}>back to main agent</Button>
      </div>
    </div>
    {id ? <Detail key={id} id={id} onBack={back} />
      : creating ? <div className="min-h-0 flex-1 overflow-y-auto" role="region" aria-label="new watcher" tabIndex={-1}>
        <WatcherForm source={source} kind={kind} onCancel={back}
          onSaved={(saved) => navigate(panel({ watchers: String(saved.id) }), { replace: true })} />
      </div>
      : <>{notice && <p ref={noticeLine} tabIndex={-1} role="status" className="m-0 flex min-h-target-pointer items-center px-gutter font-mono text-xs text-muted outline-none wrap-anywhere focus-visible:focus-indicator">
        {notice}</p>}<WatcherList source={source} kind={kind} attempt={attempt} returnTo={returnTo} home={() => heading.current?.focus({ preventScroll: true })} /></>}
  </section>
}
