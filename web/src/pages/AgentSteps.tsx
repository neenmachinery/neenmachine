// NM-254: the tool calls of a turn, as one activity group of step rows. Every disclosure starts closed; the
// transcript owns which ones are open (by call id), so a live upsert or the live-to-committed swap keeps them.
import { useEffect, useState, type ReactNode } from 'react'
import { CodeBlock, codeSurface } from '../Markdown'
import { Button, Glyph } from '../ui'
import type { StepDetail, Tool, ToolStatus } from './agentApi'

export type ReadStep = (id: string, signal: AbortSignal) => Promise<StepDetail>
export type Disclosures = { isOpen: (id: string) => boolean; setOpen: (ids: string | readonly string[], open: boolean) => void }
// Fetched details by step and status: opening fetches once, and once more after a running step ends.
export type DetailCache = Map<string, StepDetail>

const summaryStyle = `relative box-border flex min-h-target-pointer w-full cursor-pointer list-none items-start gap-[6px] px-[4px] py-[10px]
  pointer-coarse:min-h-target-coarse pointer-coarse:py-[12px] outline-none focus-visible:focus-indicator hover:bg-hover hover:text-fg
  [&::-webkit-details-marker]:hidden [&>.glyph:last-child]:mt-[3px] [&>.glyph:last-child]:size-[13px] [&>.glyph:last-child]:flex-none
  [details[open]>&>.glyph:last-child]:rotate-90`
const markStyle = 'mt-[3px] flex size-[13px] flex-none items-center justify-center'
const spinner = <span className="agent-spinner size-[13px] flex-none rounded-[50%] border border-(--color-line-control) border-t-fg motion-safe:animate-spin motion-safe:[animation-duration:750ms] motion-reduce:border-fg" aria-hidden="true" />
const statusWord: Record<ToolStatus, string> = { running: 'running', done: 'done', error: 'failed', canceled: 'canceled' }

function Mark({ status }: { status: ToolStatus }) {
  if (status === 'running') return <span className={markStyle}>{spinner}</span>
  if (status === 'error') return <span className={`${markStyle} font-medium text-danger`} aria-hidden="true">!</span>
  return <span className={`${markStyle} [&>.glyph]:size-[13px]`}><Glyph name={status === 'done' ? 'done' : 'stop'} /></span>
}

export function duration(ms: number) {
  if (ms < 100) return '<0.1s'
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)}s`
  const s = Math.floor(ms / 1000)
  return `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, '0')}s`
}
const elapsed = (s: number) => s < 60 ? `${s}s` : `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, '0')}s`

// A running step's time since `started_at`, in whole seconds, once a second. Not a live region.
function Elapsed({ since }: { since: string }) {
  const start = Date.parse(since)
  const [now, setNow] = useState(Date.now)
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(timer)
  }, [])
  return <>{elapsed(Math.max(0, Math.floor((now - start) / 1000)))}</>
}

// `spoken`: the time inside an accessible name, after a comma.
function Time({ tool, spoken }: { tool: Tool; spoken?: boolean }) {
  const value = tool.status === 'running'
    ? tool.started_at && Number.isFinite(Date.parse(tool.started_at)) && <Elapsed since={tool.started_at} />
    : tool.duration_ms != null && duration(tool.duration_ms)
  if (!value) return null
  return spoken ? <>, {value}</> : <span className="flex-none tabular-nums">{value}</span>
}

// The first lines of a text, at most a few hundred characters with the cut marker; `clipped` when the full text is
// longer. A trailing newline is not more text.
const previewLines = 6
const previewChars = 400
function preview(text: string) {
  const body = text.replace(/\n$/, '')
  let kept = body.split('\n', previewLines).join('\n')
  if (kept.length >= previewChars) kept = kept.slice(0, previewChars - 1)
  const clipped = kept.length < body.length
  return { text: clipped ? `${kept}…` : kept, clipped }
}
// The size of the clipped parts, for the "full output" label: lines when there are more than the preview shows.
function size(clipped: Part[]) {
  const texts = clipped.map((part) => part.text.replace(/\n$/, ''))
  const lines = texts.reduce((sum, text) => sum + text.split('\n').length, 0)
  if (lines > previewLines) return `${lines.toLocaleString('en')} lines`
  return `${texts.reduce((sum, text) => sum + text.length, 0).toLocaleString('en')} characters`
}

const label = 'm-0 text-[12px]/[18px] text-muted'
const previewStyle = `${codeSurface} m-0 whitespace-pre-wrap px-[.8rem] py-[.4rem]`
const fullStyle = 'max-h-[24rem] overflow-y-auto'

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

function StepBody({ tool, detail, failed, retry, disclosures }: {
  tool: Tool; detail?: StepDetail; failed: boolean; retry: () => void; disclosures: Disclosures
}) {
  if (failed) return <p className={`${label} flex flex-wrap items-center gap-x-2`}>could not load this step.<Button onClick={(event) => {
    // The button goes away when the read starts again: keep focus in the step.
    event.currentTarget.closest('details')?.querySelector('summary')?.focus()
    retry()
  }}>retry</Button></p>
  if (!detail) return <p className={label}>loading…</p>
  const shown = parts(detail)
  // The full output repeats only the parts the preview cut.
  const clipped = shown.filter((part) => preview(part.text).clipped)
  const full = `full:${tool.call_id}`
  return <div className="grid min-w-0 gap-2">
    {shown.map((part) => <div className="grid min-w-0 gap-1" key={part.name}>
      <p className={label}>{part.name}</p>
      <pre className={previewStyle}>{preview(part.text).text}</pre>
    </div>)}
    <StepFacts tool={tool} detail={detail} outputs={shown.length - 1} />
    {clipped.length > 0 && <details className="min-w-0" open={disclosures.isOpen(full)} onToggle={(event) => disclosures.setOpen(full, event.currentTarget.open)}>
      <summary className={`${summaryStyle} w-fit! py-0! items-center!`}><span>full output · {size(clipped)}</span><Glyph name="chevron" /></summary>
      {disclosures.isOpen(full) && <div className="grid min-w-0 gap-2 pt-1">{clipped.map((part) => <div className="grid min-w-0 gap-1" key={part.name}>
        <p className={label}>{part.name}</p>
        <CodeBlock className={fullStyle} label={`${tool.name} ${part.name}`}>{part.text}</CodeBlock>
      </div>)}</div>}
    </details>}
  </div>
}

function useDetail(tool: Tool, open: boolean, read: ReadStep, cache: DetailCache) {
  const key = `${tool.call_id}:${tool.status}`
  const [, setLoaded] = useState(0)
  const [failed, setFailed] = useState(false)
  const [attempt, setAttempt] = useState(0)
  // When a running step ends, its running detail stays on screen until the final one arrives.
  const detail = cache.get(key) ?? cache.get(`${tool.call_id}:running`)
  useEffect(() => {
    if (!open || cache.has(key)) return
    const ctrl = new AbortController()
    setFailed(false)
    read(tool.call_id, ctrl.signal).then((value) => {
      cache.set(key, value)
      setLoaded((n) => n + 1)
    }, () => { if (!ctrl.signal.aborted) setFailed(true) })
    return () => ctrl.abort()
  }, [open, key, attempt, read, cache, tool.call_id])
  return { detail, failed, retry: () => setAttempt((n) => n + 1) }
}

const cut = (text: string, max = 80) => text.length > max ? `${text.slice(0, max)}…` : text
// A canceled step's result that only says it was canceled repeats the status word.
const restates = (tool: Tool) => tool.status === 'canceled' && /^[\w ]{0,30}cancell?ed\.?$/i.test(tool.result?.trim() ?? '')

// The visible line is clamped to two lines; the accessible name is its own short text (name, status word, time, then the
// cut argument and result), outside the clamp, so a long argument is neither read in full nor laid out past the clip.
function StepSummary({ tool, children }: { tool: Tool; children?: ReactNode }) {
  const word = statusWord[tool.status]
  const visibleWord = tool.status === 'error' || tool.status === 'canceled'
  const result = restates(tool) ? null : tool.result
  return <>
    <span className="sr-only">{tool.name}, {word}<Time tool={tool} spoken />{tool.args != null && `, ${cut(tool.args)}`}{result && `, ${cut(result)}`}</span>
    <Mark status={tool.status} />
    <span className="line-clamp-2 min-w-0 flex-1 wrap-anywhere" aria-hidden="true">
      <span className="text-fg">{tool.name}</span>{tool.args != null && <span>({tool.args})</span>}
      {visibleWord && <span className={tool.status === 'error' ? 'text-danger' : ''}> {word}</span>}
      {result && <span> {result}</span>}
    </span>
    <span className="contents" aria-hidden="true"><Time tool={tool} /></span>
    {children}
  </>
}

function Step({ tool, read, cache, disclosures }: { tool: Tool; read?: ReadStep; cache: DetailCache; disclosures: Disclosures }) {
  const id = `step:${tool.call_id}`
  const open = disclosures.isOpen(id)
  const { detail, failed, retry } = useDetail(tool, open && !!read && !!tool.detail, read ?? noRead, cache)
  if (!read || !tool.detail) return <li className="agent-step relative box-border flex min-h-target-pointer items-start gap-[6px] px-[4px] py-[10px] pointer-coarse:min-h-target-coarse pointer-coarse:py-[12px]">
    <StepSummary tool={tool} />
  </li>
  return <li className="agent-step min-w-0"><details className="min-w-0" open={open} onToggle={(event) => disclosures.setOpen(id, event.currentTarget.open)}>
    <summary className={summaryStyle}><StepSummary tool={tool}><Glyph name="chevron" /></StepSummary></summary>
    {open && <div className="min-w-0 pt-[6px] pb-3 ps-[23px] pe-[4px]"><StepBody tool={tool} detail={detail} failed={failed} retry={retry} disclosures={disclosures} /></div>}
  </details></li>
}
const noRead: ReadStep = () => Promise.reject(new Error('no step detail'))

function groupLabel(tools: Tool[]) {
  const running = tools.filter((tool) => tool.status === 'running')
  const count = `${tools.length} ${tools.length === 1 ? 'step' : 'steps'}`
  if (running.length) return `running ${[...new Set(running.map((tool) => tool.name))].join(', ')}… · ${count}`
  const failed = tools.filter((tool) => tool.status === 'error').length
  const canceled = tools.filter((tool) => tool.status === 'canceled').length
  const timed = tools.filter((tool) => tool.duration_ms != null)
  return [count, failed && `${failed} failed`, canceled && `${canceled} canceled`,
    timed.length > 0 && duration(timed.reduce((sum, tool) => sum + tool.duration_ms!, 0))].filter(Boolean).join(' · ')
}

function groupStatus(tools: Tool[]): ToolStatus {
  if (tools.some((tool) => tool.status === 'running')) return 'running'
  if (tools.some((tool) => tool.status === 'error')) return 'error'
  return tools.some((tool) => tool.status === 'done') ? 'done' : 'canceled'
}

// A group is open while any of its steps is marked open-in-group, so it stays open when a commit gives it another
// shape (a reply between two steps splits one live group in two). Opening or closing it marks all its steps.
export function ActivityGroup({ tools, read, cache, disclosures }: {
  tools: Tool[]; read?: ReadStep; cache: DetailCache; disclosures: Disclosures
}) {
  const members = tools.map((tool) => `group:${tool.call_id}`)
  const open = members.some(disclosures.isOpen)
  const unmarked = open ? members.filter((id) => !disclosures.isOpen(id)) : []
  // A step that joins an open group belongs to it.
  useEffect(() => { if (unmarked.length) disclosures.setOpen(unmarked, true) })
  const status = groupStatus(tools)
  const text = groupLabel(tools)
  // A closed running group still shows how long its oldest running step has run.
  const since = tools.find((tool) => tool.status === 'running' && tool.started_at && Number.isFinite(Date.parse(tool.started_at)))?.started_at
  return <li className="agent-tool-group -mt-[14px] min-w-0 font-mono text-[13px]/[20px] text-muted"><details open={open} onToggle={(event) => disclosures.setOpen(members, event.currentTarget.open)}>
    <summary className={`${summaryStyle} w-fit! max-w-full`}>
      <Mark status={status} />
      <span className="min-w-0 wrap-anywhere tabular-nums">{text}{since && <> · <Elapsed since={since} /></>}</span>
      <Glyph name="chevron" />
    </summary>
    {/* A closed group renders no steps: a 256-step turn costs nothing until it is opened. */}
    {open && <ol className="m-0 list-none border-s border-line-soft ps-2 [&>li+li]:border-t [&>li+li]:border-line-soft" role="list">
      {tools.map((tool) => <Step key={tool.call_id} tool={tool} read={read} cache={cache} disclosures={disclosures} />)}
    </ol>}
  </details></li>
}
