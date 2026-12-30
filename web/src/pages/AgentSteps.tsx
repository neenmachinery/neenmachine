// NM-254, NM-309: the steps of a turn (tool calls and reasoning) in the turn's one details row. Which disclosures are open,
// and where focus goes when a row's node is replaced, belong to the transcript (`useTranscriptDisclosures`): each summary
// names its id.
import { useEffect, useRef, useState, useSyncExternalStore, type ReactNode } from 'react'
import { CodeBlock } from '../Markdown'
import { Button, Glyph, Icon } from '../ui'
import { date } from '../Time'
import type { Message, Reasoning, ReasoningDetail, Step as StepRow, StepDetail, Tool, ToolStatus } from './agentApi'
import { disclosureId, type Disclosures } from './useTranscriptDisclosures'

type Read<T> = (id: string, signal: AbortSignal) => Promise<T>
// The steps endpoint, read as a tool call's detail or a reasoning block's full text.
export type Readers = { step: Read<StepDetail>; reasoning: Read<ReasoningDetail> }
// Fetched details: a step's by id and status (opening fetches once, and once more after a running step ends), a committed
// reasoning block's full text by id. `shown`: a live block's full text as last shown, kept on screen when its row commits
// until the read answers.
export type DetailCache = { steps: Map<string, StepDetail>; reasoning: Map<string, ReasoningDetail>; shown: Map<string, string> }
export const detailCache = (): DetailCache => ({ steps: new Map(), reasoning: new Map(), shown: new Map() })

const summaryStyle = `relative box-border flex min-h-target-pointer w-full cursor-pointer list-none items-start gap-[6px] px-[4px] py-[11px]
  pointer-coarse:min-h-target-coarse pointer-coarse:py-[13px] touch-manipulation outline-none focus-visible:focus-indicator
  [@media(hover:hover)_and_(pointer:fine)]:hover:bg-hover [@media(hover:hover)_and_(pointer:fine)]:hover:text-fg
  [&::-webkit-details-marker]:hidden [&>.glyph:last-child]:mt-[3px] [&>.glyph:last-child]:size-[13px] [&>.glyph:last-child]:flex-none
  [details[open]>&>.glyph:last-child]:rotate-90`
const markStyle = 'mt-[3px] flex size-[13px] flex-none items-center justify-center'
const spinner = <span className="agent-spinner size-[13px] flex-none rounded-[50%] border border-(--color-line-control) border-t-fg motion-safe:animate-spin motion-safe:[animation-duration:750ms] motion-reduce:border-fg" aria-hidden="true" />
const statusWord: Record<ToolStatus, string> = { running: 'running', done: 'done', error: 'failed', canceled: 'canceled' }

function Mark({ status }: { status: ToolStatus }) {
  if (status === 'running') return <span className={markStyle}>{spinner}</span>
  if (status === 'error') return <span className={`${markStyle} text-danger [&>.icon]:size-[13px]`}><Icon name="close" /></span>
  return <span className={`${markStyle} [&>.glyph]:size-[13px]`}><Glyph name={status === 'done' ? 'done' : 'stop'} /></span>
}

// Strip the MCP server prefix up to and including the first `__` (`nm__nm_query` -> `nm_query`, `nm__message` -> `message`).
function toolLabel(name: string) {
  const split = name.indexOf('__')
  return split >= 0 && split + 2 < name.length ? name.slice(split + 2) : name
}

// One duration formatter (`0.4s`, `12s`, `1m 05s`, `1h 02m`); omits finished durations under 0.1 s, ticks whole seconds when live.
function duration(ms: number, whole = false): string {
  const clamped = Math.max(0, ms)
  if (!whole) {
    if (clamped < 100) return ''
    if (clamped < 10_000) {
      const tenths = Math.round(clamped / 100) / 10
      if (tenths < 10) return Number.isInteger(tenths) ? `${tenths}s` : `${tenths.toFixed(1)}s`
    }
  }
  const s = whole ? Math.floor(clamped / 1000) : Math.round(clamped / 1000)
  if (s < 60) return `${s}s`
  if (s < 3600) return `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, '0')}s`
  return `${Math.floor(s / 3600)}h ${String(Math.floor((s % 3600) / 60)).padStart(2, '0')}m`
}

// One shared 1 s clock for every live Elapsed display, so a running group label and its running step show the same
// second in the same frame.
const clockListeners = new Set<() => void>()
let clockNow = Date.now()
let clockTimer: ReturnType<typeof setInterval> | undefined

function getClockNow() {
  if (clockTimer === undefined) {
    const now = Date.now()
    if (now - clockNow >= 1000) clockNow = now
  }
  return clockNow
}

function subscribeClock(listener: () => void) {
  if (clockListeners.size === 0) {
    clockNow = Date.now()
    clockTimer = setInterval(() => {
      clockNow = Date.now()
      for (const notify of clockListeners) notify()
    }, 1000)
  }
  clockListeners.add(listener)
  return () => {
    clockListeners.delete(listener)
    if (clockListeners.size === 0 && clockTimer !== undefined) {
      clearInterval(clockTimer)
      clockTimer = undefined
    }
  }
}

// A running step's time since `started_at`, in whole seconds, once a second. Not a live region.
function Elapsed({ since }: { since: string }) {
  const start = Date.parse(since)
  const now = useSyncExternalStore(subscribeClock, getClockNow)
  return <>{duration(now - start, true)}</>
}

// `spoken`: the time inside an accessible name, after a comma. A running step's ticking time is not spoken: a name that
// changes every second is read again by some screen readers.
function Time({ tool, spoken }: { tool: Tool; spoken?: boolean }) {
  if (spoken && tool.status === 'running') return null
  const value = tool.status === 'running'
    ? tool.started_at && Number.isFinite(Date.parse(tool.started_at)) && <Elapsed since={tool.started_at} />
    : tool.duration_ms != null && duration(tool.duration_ms)
  if (!value) return null
  return spoken ? <>, {value}</> : <span className="min-w-14 flex-none text-right tabular-nums">{value}</span>
}

const label = 'm-0 text-2xs text-muted'

type Part = { name: string; text: string }
// The parts of a detail, in reading order: arguments, then the result (bash: its streams).
function parts(detail: StepDetail): Part[] {
  const found: Part[] = [{ name: 'arguments', text: detail.args.text }]
  const result = detail.result
  if (!result) return found
  if (result.stdout != null || result.stderr != null) {
    if (result.stdout) found.push({ name: 'stdout', text: result.stdout })
    if (result.stderr) found.push({ name: 'stderr', text: result.stderr })
    if (!result.stdout && !result.stderr && result.text) found.push({ name: 'result', text: result.text })
  } else if (result.text) found.push({ name: 'result', text: result.text })
  return found
}

// What a step's result says beyond its text: no result yet, exit code, cwd, images, and a cut before storage.
function StepFacts({ tool, detail, outputs }: { tool: Tool; detail: StepDetail; outputs: number }) {
  const result = detail.result
  const facts = [
    result?.exit_code != null && `exit ${result.exit_code}`,
    result?.cwd_after && `cwd ${result.cwd_after}`,
    result?.images ? `${result.images} ${result.images === 1 ? 'image' : 'images'}` : '',
  ].filter(Boolean)
  return <>
    {!result ? <p className={label}>{tool.status === 'running' ? 'no result yet.' : 'no result.'}</p>
      : outputs === 0 && <p className={label}>no output.</p>}
    {facts.length > 0 && <p className={`${label} wrap-anywhere`}>{facts.join(' · ')}</p>}
    {(detail.args.truncated || result?.truncated) && <p className={label}>the text was cut before it was stored.</p>}
  </>
}

function StepBody({ tool, detail, failed, retry }: {
  tool: Tool; detail?: StepDetail; failed: boolean; retry: () => void
}) {
  if (failed) return <p className={`${label} flex flex-wrap items-center gap-x-2`}>could not load this step.<Button onClick={(event) => {
    // The button goes away when the read starts again: keep focus in the step.
    event.currentTarget.closest('details')?.querySelector('summary')?.focus()
    retry()
  }}>retry</Button></p>
  if (!detail) return <p className={label}>loading…</p>
  const shown = parts(detail)
  const name = toolLabel(tool.name)
  return <div className="grid min-w-0 gap-2">
    {shown.map((part) => <div className="grid min-w-0 gap-1" key={part.name} data-disclosure={disclosureId.code(tool.call_id, part.name)}>
      <p className={label}>{part.name}</p>
      <CodeBlock className="text-xs!" label={`${name} ${part.name}`}>{part.text}</CodeBlock>
    </div>)}
    <StepFacts tool={tool} detail={detail} outputs={shown.length - 1} />
  </div>
}

// A cached read: `read` runs once per key while it is given (the row is open), and again on retry after a failure.
function useLoaded<T>(cache: Map<string, T>, key: string, id: string, read?: Read<T>) {
  const [, setLoaded] = useState(0)
  const [failed, setFailed] = useState(false)
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    if (!read || cache.has(key)) return
    const ctrl = new AbortController()
    setFailed(false)
    read(id, ctrl.signal).then((value) => {
      cache.set(key, value)
      setLoaded((n) => n + 1)
    }, () => { if (!ctrl.signal.aborted) setFailed(true) })
    return () => ctrl.abort()
  }, [key, attempt, read, cache, id])
  return { value: cache.get(key), failed, retry: () => setAttempt((n) => n + 1) }
}

const cut = (text: string, max = 80) => text.length > max ? `${text.slice(0, max)}…` : text
// Drop result text that only restates the status word, and strip a leading status prefix (`Failed: timeout` -> `timeout`).
function stepResult(tool: Tool): string | null {
  const raw = tool.result?.trim()
  if (!raw) return null
  if (tool.status === 'canceled') {
    if (/^(?:(?:tool |command )?(?:execution )?)?cancell?ed\.?$/i.test(raw)) return null
    return raw.replace(/^cancell?ed\s*[:\-–—]\s*/i, '').trim() || null
  }
  if (tool.status === 'error') {
    if (/^(?:(?:tool |command )?(?:execution )?)?(?:failed|error)\.?$/i.test(raw)) return null
    return raw.replace(/^(?:failed|error)\s*[:\-–—]\s*/i, '').trim() || null
  }
  if (tool.status === 'running' && /^(?:(?:tool |command )?(?:execution )?)?running\.?$/i.test(raw)) return null
  return raw
}

// Closed, arguments clamp to two lines; a non-done status word and reason sit in their own unclamped segment so long
// arguments never clip them away. Open, the body shows arguments and result in full, so the summary keeps only the
// label and status. The accessible name is its own short text outside the clamp, so a long argument is neither read
// in full nor laid out past the clip.
function StepSummary({ tool, open = false, children }: { tool: Tool; open?: boolean; children?: ReactNode }) {
  const name = toolLabel(tool.name)
  const word = statusWord[tool.status]
  const visibleWord = tool.status !== 'done'
  const args = tool.args?.trim() ? tool.args : null
  const result = stepResult(tool)
  return <>
    <span className="sr-only">{name}, {word}<Time tool={tool} spoken />{args && `, ${cut(args)}`}{result && `, ${cut(result)}`}</span>
    <Mark status={tool.status} />
    <span className="agent-step-summary flex min-w-0 flex-1 flex-wrap items-baseline gap-x-1.5" aria-hidden="true">
      <span className="line-clamp-2 min-w-0 max-w-full wrap-anywhere">
        {/* Open, the body below shows the full arguments and result: name and status alone. */}
        <span className="text-fg">{name}</span>{!open && args && <span> {args}</span>}
        {!open && !visibleWord && result && <span> → {result}</span>}
        {visibleWord && ' · '}
      </span>
      {visibleWord && <span className="min-w-0 max-w-full wrap-anywhere">
        <span className={tool.status === 'error' ? 'text-danger' : ''}>{word}</span>{!open && result && <span>: {result}</span>}
      </span>}
    </span>
    <span className="contents" aria-hidden="true"><Time tool={tool} /></span>
    {children}
  </>
}

function Step({ tool, read, cache, disclosures }: { tool: Tool; read?: Readers; cache: DetailCache; disclosures: Disclosures }) {
  const id = disclosureId.step(tool.call_id)
  const open = disclosures.isOpen(id)
  const loaded = useLoaded(cache.steps, `${tool.call_id}:${tool.status}`, tool.call_id, open && tool.detail ? read?.step : undefined)
  // When a running step ends, its running detail stays on screen until the final one arrives.
  const detail = loaded.value ?? cache.steps.get(`${tool.call_id}:running`)
  if (!read || !tool.detail) return <li className="agent-step relative box-border flex min-h-target-pointer items-start gap-[6px] px-[4px] py-[11px] pointer-coarse:min-h-target-coarse pointer-coarse:py-[13px]">
    <StepSummary tool={tool}><span className="mt-[3px] size-[13px] flex-none" aria-hidden="true" /></StepSummary>
  </li>
  return <li className="agent-step min-w-0"><details className="min-w-0" open={open} onToggle={(event) => disclosures.setOpen(id, event.currentTarget.open)}>
    <summary className={summaryStyle} data-disclosure={id}><StepSummary tool={tool} open={open}><Glyph name="chevron" /></StepSummary></summary>
    {open && <div className="min-w-0 px-[4px] pt-[6px] pb-3"><StepBody tool={tool} detail={detail} failed={loaded.failed} retry={loaded.retry} /></div>}
  </details></li>
}

// The one-line label and the accessible name: one line, without the `**` pairs of a Codex summary's bold title.
const oneLine = (text: string) => text.replace(/\*\*(.+?)\*\*/g, '$1').replace(/\s+/g, ' ').trim()
const reasoningBodyStyle = 'm-0 whitespace-pre-wrap wrap-anywhere text-xs text-muted outline-none focus-visible:focus-indicator'

// The full text: a live block's own, an unclipped committed block's own, or a clipped committed block's read once it opens.
// When a live block commits, its text stays until the read answers, so the region keeps its node and focus.
function ReasoningBody({ reasoning, read, cache }: { reasoning: Reasoning; read?: Readers; cache: DetailCache }) {
  const needsRead = !reasoning.live && reasoning.clipped && !!read?.reasoning
  const loaded = useLoaded(cache.reasoning, reasoning.id, reasoning.id, needsRead ? read?.reasoning : undefined)
  if (reasoning.live) cache.shown.set(reasoning.id, reasoning.text.trim())
  else if (loaded.value) cache.shown.delete(reasoning.id)
  const text = reasoning.live ? reasoning.text.trim()
    : !needsRead ? reasoning.text.trim()
    : loaded.value?.text ?? cache.shown.get(reasoning.id)
  // Text that changes other than by growing (a late redaction) gets a new region so focus restores cleanly.
  const last = useRef({ text, generation: 0 })
  if (text != null && last.current.text != null && !text.startsWith(last.current.text)) last.current.generation += 1
  if (text != null) last.current.text = text
  if (loaded.failed && text == null) return <p className={`${label} flex flex-wrap items-center gap-x-2`}>could not load the reasoning.<Button onClick={(event) => {
    event.currentTarget.closest('details')?.querySelector('summary')?.focus()
    loaded.retry()
  }}>retry</Button></p>
  if (text == null) return <p className={label}>loading…</p>
  // Plain text, never Markdown: the model's text must not become links or markup.
  return <div key={last.current.generation} className={reasoningBodyStyle} tabIndex={0} role="region" aria-label="reasoning" data-disclosure={disclosureId.code(reasoning.id, 'text')}>{text}</div>
}

function ReasoningStep({ reasoning, streaming, read, cache, disclosures }: {
  reasoning: Reasoning; streaming: boolean; read?: Readers; cache: DetailCache; disclosures: Disclosures
}) {
  const id = disclosureId.step(reasoning.id)
  const open = disclosures.isOpen(id)
  const line = oneLine(reasoning.text)
  return <li className="agent-step min-w-0"><details className="min-w-0" open={open} onToggle={(event) => disclosures.setOpen(id, event.currentTarget.open)}>
    <summary className={summaryStyle} data-disclosure={id}>
      <span className="sr-only">reasoning{reasoning.summary && ', summary'}{line && `, ${cut(line)}`}</span>
      <span className={`${markStyle} [&>.glyph]:size-[13px]`}>{streaming ? spinner : <Glyph name="explainer" />}</span>
      <span className="line-clamp-2 min-w-0 flex-1 wrap-anywhere" aria-hidden="true">
        {/* Open, the body below shows the full text: the label alone. */}
        <span className="text-fg">reasoning</span>{reasoning.summary && <span> summary</span>}{line && !open && <span> {line}</span>}
      </span>
      <Glyph name="chevron" />
    </summary>
    {open && <div className="min-w-0 px-[4px] pt-[6px] pb-3"><ReasoningBody reasoning={reasoning} read={read} cache={cache} /></div>}
  </details></li>
}

function groupStatus(steps: StepRow[], streaming: boolean): ToolStatus {
  const tools = steps.flatMap((step) => step.kind === 'tool' ? [step.tool] : [])
  if (streaming || tools.some((tool) => tool.status === 'running')) return 'running'
  if (tools.some((tool) => tool.status === 'error')) return 'error'
  return tools.some((tool) => tool.status === 'canceled') ? 'canceled' : 'done'
}

function groupLabel(steps: StepRow[], streaming: boolean, status: ToolStatus): { head: string; tail: string[] } {
  const tools = steps.flatMap((step) => step.kind === 'tool' ? [step.tool] : [])
  const reasonings = steps.length - tools.length
  const counts = [
    tools.length > 0 && `${tools.length} ${tools.length === 1 ? 'tool' : 'tools'}`,
    reasonings > 0 && `${reasonings} reasoning`,
  ].filter((part): part is string => Boolean(part))
  const running = tools.filter((tool) => tool.status === 'running')
  if (running.length) {
    const names = [...new Set(running.map((tool) => toolLabel(tool.name)))].join(', ')
    return { head: `running ${names}`, tail: steps.length > 1 ? counts : [] }
  }
  if (streaming) return { head: 'reasoning', tail: steps.length > 1 ? counts : [] }
  const failed = tools.filter((tool) => tool.status === 'error').length
  const canceled = tools.filter((tool) => tool.status === 'canceled').length
  const timed = tools.filter((tool) => tool.duration_ms != null)
  const total = timed.length > 0 ? duration(timed.reduce((sum, tool) => sum + tool.duration_ms!, 0)) : ''
  const parts = status === 'canceled'
    ? [total ? `stopped after ${total}` : 'stopped', ...counts, canceled < tools.length && `${canceled} canceled`]
    : [total && `worked ${total}`, ...counts, failed && `${failed} failed`, canceled && `${canceled} canceled`]
  const [head = '', ...tail] = parts.filter((part): part is string => Boolean(part))
  return { head, tail }
}

// What a turn's details say beyond its steps, from the turn's own rows only (never a current reading such as the
// account): when its message was recorded (with the finished turn, so not when it was sent), whether it was a host
// event, and which replies went to the phone.
export type TurnFacts = { at?: string; host: boolean; replies: Message[] }

const clip = (text: string) => text.length > 60 ? `${text.slice(0, 60).trimEnd()}…` : text
function factLines({ at, host, replies }: TurnFacts) {
  const time = at && Number.isFinite(Date.parse(at)) ? date.format(new Date(at)) : ''
  const lines = [host ? `host event${time && ` · ${time}`}` : time && `recorded ${time}`]
  const texted = replies.filter((reply) => reply.state === 'sent')
  if (texted.length) lines.push(...texted.map((reply) => `texted to your phone: ${reply.attachment ? reply.attachment.name : `“${clip(reply.text)}”`}`))
  else if (replies.length) lines.push('replies shown here only, not texted')
  return lines.filter(Boolean)
}

// One quiet disclosure per turn, in the thread and the dock: every step, then its facts and work summary. Closed, it says
// only `details`, or what is wrong (`N failed`, `stopped`), or, while the turn runs, what runs now and for how long.
// `streaming`: the id of the reasoning block that streams now, if any.
export function TurnDetails({ members, steps, facts, live, streaming, read, cache, disclosures }: {
  members: string[]; steps: StepRow[]; facts: TurnFacts; live: boolean; streaming?: string; read?: Readers; cache: DetailCache
  disclosures: Disclosures
}) {
  const open = disclosures.groupOpen(members)
  const thinking = !!streaming && steps.some((step) => step.id === streaming)
  const status = groupStatus(steps, thinking)
  const { head, tail } = groupLabel(steps, thinking, status)
  const running = live && status === 'running'
  // A closed running turn still shows how long its oldest running step has run.
  const since = steps.find((step): step is Extract<StepRow, { kind: 'tool' }> => step.kind === 'tool' && step.tool.status === 'running'
    && !!step.tool.started_at && Number.isFinite(Date.parse(step.tool.started_at)))?.tool.started_at
  const failed = steps.filter((step) => step.kind === 'tool' && step.tool.status === 'error').length
  const summary = [head, ...tail].join(' · ')
  const lines = factLines(facts)
  return <li className="agent-tool-group -mt-[14px] min-w-0 font-mono text-xs text-muted"><details open={open} onToggle={(event) => disclosures.setGroupOpen(members, event.currentTarget.open)}>
    <summary className={summaryStyle} data-disclosure={disclosureId.group(members)}>
      {(running || status === 'error') && <Mark status={status} />}
      <span className={`min-w-0 wrap-anywhere tabular-nums ${status === 'error' ? 'text-danger' : ''}`}>{running
        ? <>{head}{since && <span aria-hidden="true"> · <Elapsed since={since} /></span>}</>
        : status === 'error' ? `${failed} failed` : status === 'canceled' ? 'stopped' : 'details'}</span>
      <Glyph name="chevron" />
    </summary>
    {/* A closed turn renders no steps: a 256-step turn costs nothing until it is opened. */}
    {open && steps.length > 0 && <ol className="m-0 list-none border-s border-line-soft ps-2 [&>li+li]:border-t [&>li+li]:border-line-soft" role="list">
      {steps.map((step) => step.kind === 'tool'
        ? <Step key={step.id} tool={step.tool} read={read} cache={cache} disclosures={disclosures} />
        : <ReasoningStep key={step.id} reasoning={step.reasoning} streaming={step.id === streaming} read={read} cache={cache} disclosures={disclosures} />)}
    </ol>}
    {/* After the steps: facts that arrive when the turn's message commits never move a step. */}
    {open && (lines.length > 0 || summary) && <div className="agent-turn-facts grid gap-0.5 px-[4px] py-[6px] tabular-nums wrap-anywhere">
      {lines.map((line) => <p className="m-0" key={line}>{line}</p>)}
      {summary && <p className="agent-group-summary m-0">{summary}</p>}
    </div>}
  </details></li>
}
