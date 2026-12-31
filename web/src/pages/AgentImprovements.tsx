// NM-265 S2: read-only review of recorded corrections, inert proposals, saved batches, and append-only transitions.
// All correction/proposal/document/diff content is rendered as plain text. "send approval text" only submits a
// server-provided inert command through the normal web message endpoint; it never mutates proposal state directly.
import { type ReactNode, useEffect, useId, useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router'
import { Ago } from '../Time'
import { Button, Glyph, Note, StateMessage, StatusBadge, buttonStyle, focusLanding } from '../ui'
import { useUrlParams } from '../urlParams'
import { useCopy } from '../useCopy'
import { useOwnedValue, useOwnedWrite } from './agentOutage'
import { useResidentThread } from './MainThreadOwner'
import { useOwnedPages } from './useOwnedPages'
import {
  type ImprovementBatchDelivery,
  type ImprovementCodeChild,
  type ImprovementCodeFacts,
  type ImprovementCorrection,
  type ImprovementCorrectionState,
  type ImprovementFilterState,
  type ImprovementProposalCounts,
  type ImprovementProposalDetail,
  type ImprovementProposalState,
  type ImprovementRisk,
  type ImprovementTransition,
  type ImprovementTransitionResult,
  MainRefusal,
  improvementCorrectionStates,
  improvementFilterStates,
  readImprovementBatches,
  readImprovementCorrections,
  readImprovementProposal,
  readImprovementProposals,
  rollbackImprovement,
  sendMain,
} from './agentMainApi'
import { usePanelLanding } from './agentPanels'

type Tab = 'proposals' | 'batches' | 'corrections'
type ProposalFilter = 'all' | ImprovementFilterState
type CorrectionFilter = 'all' | ImprovementCorrectionState
type Tone = 'neutral' | 'good' | 'warn' | 'bad'

const PAGE_LIMIT = 20
const PROPOSAL_ID_RE = /^IMP-[0-9]{1,18}$/
const linkButton = `button ${buttonStyle} h-target-pointer min-h-target-pointer min-w-target-pointer pointer-coarse:h-target-coarse pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse max-[700px]:h-target-coarse max-[700px]:min-h-target-coarse max-[700px]:min-w-target-coarse`
const rowLink = 'grid min-w-0 grid-cols-[minmax(0,1fr)] min-h-[47px] gap-1 px-gutter py-2.5 text-fg no-underline outline-none focus-visible:focus-indicator focus-visible:outline-offset-[-2px] hover:bg-hover pointer-coarse:min-h-target-coarse'
const inlineLink = 'inline-flex min-h-target-pointer min-w-target-pointer touch-manipulation items-center text-fg underline decoration-line-strong underline-offset-[.2em] outline-none hover:decoration-current focus-visible:focus-indicator pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse max-[700px]:min-h-target-coarse max-[700px]:min-w-target-coarse'
const filterButton = 'ghost h-target-pointer min-h-target-pointer min-w-target-pointer max-[700px]:min-h-target-coarse max-[700px]:min-w-target-coarse pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse'

// The states in which the server takes an exact approval (improvements.approve): a pending proposal, and a blocked one
// retried with a fresh command. An applied proposal only replays its receipt; `approved` waits on its apply.
const approvable: ReadonlySet<ImprovementProposalState> = new Set(['pending', 'blocked'])
const label = (value: string) => value.replace(/_/g, ' ')
const failure = (error: unknown, fallback: string) => error instanceof MainRefusal && error.code
  ? error.message.charAt(0).toLowerCase() + error.message.slice(1) : fallback
const code = (error: unknown) => error instanceof MainRefusal ? error.code : ''

const proposalStateTone: Record<ImprovementProposalState, Tone> = {
  pending: 'warn',
  needs_revision: 'warn',
  blocked: 'warn',
  blocked_engine_feature: 'neutral',
  approved: 'neutral',
  review_ready: 'good',
  applied: 'good',
  failed: 'bad',
  rolled_back: 'warn',
  dismissed: 'neutral',
}

const riskTone: Record<ImprovementRisk, Tone> = { low: 'neutral', medium: 'warn', high: 'bad' }
const privacyTone: Record<string, Tone> = { passed: 'good', warn: 'warn', failed: 'bad', unchecked: 'neutral' }
const deliveryTone: Record<ImprovementBatchDelivery, Tone> = {
  pending: 'neutral', sent: 'good', silent: 'neutral', failed: 'bad', skipped: 'warn',
}
const transitionTone: Record<ImprovementTransitionResult, Tone> = {
  done: 'good', failed: 'bad', stale: 'warn', unknown: 'warn', refused: 'bad',
}
const severityTone: Record<string, Tone> = { low: 'neutral', medium: 'neutral', high: 'warn', critical: 'bad' }
// Display words only: the stored codes stay as they are.
// `stopped` names the PR end when a child row was still open as the PR closed or merged.
function childLine(child: ImprovementCodeChild, stopped: string | null) {
  const open = child.state === 'spawn_pending' || child.state === 'spawn_unknown' || child.state === 'spawned'
  let status = open ? (stopped ? `stopped: ${stopped}` : child.state === 'spawned' ? 'running' : 'starting')
    : child.state === 'refused' ? 'not started' : 'finished'
  if (child.state === 'ended' && child.child_status && child.child_status !== 'completed') status += ` (${label(child.child_status)})`
  const parts = [status, `attempt ${child.attempt}`]
  if (child.report_status && child.report_status !== 'done') parts.push(`report ${child.report_status}`)
  if (child.verdict) parts.push(`verdict ${child.verdict}`)
  return parts.join(' · ')
}

// A blocked code proposal's reason in plain words. An engine refusal names the child it did not start.
function blockedText(reason: string, facts: ImprovementCodeFacts | null): string {
  if (reason === 'pr_missing') return 'the worker finished, but GitHub shows no PR for its branch.'
  if (reason === 'pr_mismatch') return "the PR on GitHub does not match the worker's report."
  if (reason === 'review_failed_to_run') return 'the review finished without a verdict on the current head.'
  const role = facts?.reviewer?.state === 'refused' && facts.reviewer.error_code === reason ? 'reviewer'
    : facts?.worker.state === 'refused' && facts.worker.error_code === reason ? 'worker' : 'worker or reviewer'
  return `the engine refused to start the ${role} (${label(reason)}).`
}

// Transition details the code flow writes, in plain words; any other detail shows as stored.
function transitionText(detail: string, facts: ImprovementCodeFacts | null): string {
  if (!detail.startsWith('code flow: ')) return detail
  const rest = detail.slice('code flow: '.length)
  if (rest === 'pr head recorded') return 'new PR head.'
  if (rest === 'head changed') return 'new PR head: an earlier review does not count for it.'
  if (rest === 'pr_closed') return 'PR closed without merge.'
  if (rest === 'merged on GitHub') return 'merged on GitHub.'
  if (rest === 'merged on GitHub (not review_ready)') return 'merged on GitHub before it was review ready.'
  if (rest === 'reviewer verdict fail on the exact head') return 'the review failed on the current head.'
  const pass = /^verdict pass, ci (\w+)$/.exec(rest)
  if (pass) return `the review passed; ci ${ciLabel(pass[1])} on the current head.`
  const ci = /^ci (\w+)$/.exec(rest)
  if (ci) return `ci ${ciLabel(ci[1])} on the current head.`
  const worker = /^worker_(\w+)$/.exec(rest)
  if (worker) return `the worker finished without a done report (${label(worker[1])}).`
  return blockedText(rest, facts)
}

const reviewTone = (verdict: string | null): Tone =>
  verdict === 'pass' ? 'good' : verdict === 'fail' ? 'bad' : verdict === 'stale' ? 'warn' : 'neutral'
const ciTone = (state: string | null): Tone =>
  state === 'green' ? 'good' : state === 'red' ? 'bad' : 'neutral'
const ciLabel = (state: string) => state === 'red' ? 'failing' : state
// The one PR url shape the server records (code_flow._PR_URL); anything else is shown as text, never linked.
const PR_URL_RE = /^https:\/\/github\.com\/neenmachinery\/neenmachine\/pull\/[1-9][0-9]*$/

function improvementsUrl(options: {
  proposal?: string | null
  tab?: Tab
  state?: ProposalFilter
  cstate?: CorrectionFilter
} = {}) {
  const next = new URLSearchParams()
  next.set('improvements', options.proposal ?? '')
  if (options.tab && options.tab !== 'proposals') next.set('tab', options.tab)
  if (options.state && options.state !== 'all') next.set('state', options.state)
  if (options.cstate && options.cstate !== 'all') next.set('cstate', options.cstate)
  return `/agent?${next.toString()}`
}

function sendRefusalText(cause: unknown): string {
  if (!(cause instanceof MainRefusal)) return 'message not confirmed. check the main thread before trying again.'
  if (cause.code === 'engine_unavailable') return 'sending is off: the engine is unavailable.'
  return `not sent (${cause.code || cause.status}).`
}

// The rows stay while a refresh failed; the failed read is on the surface's alert, with its retry.
function StaleBanner({ what }: { what: string }) {
  return <p className="mx-gutter my-2 border border-orange bg-stripe px-3 py-2 font-mono text-xs text-orange wrap-anywhere">showing last loaded {what} — refresh failed.</p>
}
// A list's failed first page (or its refresh, while the last rows stay) and failed older page, on the surface's alert.
const pageText = (what: string, label: string) => (cause: unknown, stale: boolean) => stale ? `cannot refresh ${what}.` : failure(cause, `cannot load ${label}.`)
const moreText = (what: string) => () => `cannot load older ${what}.`

// Each line hangs: a wrapped continuation indents past the +/- column, so long diff lines never overflow horizontally.
function WrappedDiff({ text }: { text: string }) {
  return <pre className="m-0 whitespace-pre-wrap border border-line-soft bg-canvas p-2.5 font-mono text-xs/[18px] wrap-anywhere [font-variant-ligatures:none]">
    {text.split('\n').map((line, index) => <span key={index}
      className={`block ps-[2ch] -indent-[2ch] ${line.startsWith('+') && !line.startsWith('+++') ? 'text-positive'
        : line.startsWith('-') && !line.startsWith('---') ? 'text-danger' : line.startsWith('@@') ? 'text-muted' : ''}`}>
      {line || ' '}
    </span>)}
  </pre>
}

function PlainDocument({ label: heading, text, truncated, defaultOpen = false }: {
  label: string; text: string; truncated: boolean; defaultOpen?: boolean
}) {
  const [open, setOpen] = useState(defaultOpen)
  const panelId = useId()
  return <div className="grid min-w-0 gap-1.5">
    <div className="flex flex-wrap items-center gap-2">
      <Button aria-expanded={open} aria-controls={open ? panelId : undefined} onClick={() => setOpen((shown) => !shown)}>
        <span className={`inline-flex size-3.5 items-center justify-center ${open ? 'rotate-90' : ''}`} aria-hidden="true"><Glyph name="chevron" /></span>
        {open ? `hide ${heading}` : `show ${heading}`}
      </Button>
      {truncated && <span className="font-mono text-2xs text-muted">shortened to 16 KiB</span>}
    </div>
    {open && <div id={panelId} className="grid min-w-0 gap-1">
      <pre className="m-0 whitespace-pre-wrap border border-line-soft bg-canvas p-2.5 font-mono text-xs/[18px] text-fg wrap-anywhere [font-variant-ligatures:none]">
        {text || '(empty)'}
      </pre>
      {truncated && <p className="m-0 font-mono text-2xs text-muted">document shortened to 16 KiB for review.</p>}
    </div>}
  </div>
}

// Renders only a server-provided inert exact command; never synthesizes one. Submitting queues the literal text
// through POST /agent/api/main/messages as a visible operator event with zero direct proposal state mutation.
function ApprovalCommandBox({ command, onOpenThread }: { command: string; onOpenThread: () => void }) {
  const thread = useResidentThread()
  const { status: copyStatus, copy } = useCopy(command)
  const [sending, setSending] = useState(false)
  const [sentNotice, setSentNotice] = useState('')
  const [sendError, setSendError] = useState('')
  const sendErrorId = useId()
  const sends = useOwnedWrite(() => false, { outcome: sendError })
  const inFlight = useRef(false)

  const loading = !thread.conversationId
  const blocked = loading || thread.kind === 'configuration'
  const blockReason = loading ? 'waiting for main thread to load.'
    : thread.kind === 'configuration' ? 'sending is off until the engine configuration is fixed.'
    : ''

  const submitCommand = async () => {
    if (blocked || inFlight.current) return
    inFlight.current = true
    setSending(true)
    setSentNotice('')
    setSendError('')
    try {
      const receipt = await sends.run(() => sendMain({ text: command, delivery_id: crypto.randomUUID() }))
      setSentNotice(receipt.position != null
        ? `queued in main thread, position ${receipt.position + 1}.`
        : 'sent to main thread.')
    } catch (cause) {
      setSendError(sendRefusalText(cause))
    } finally {
      inFlight.current = false
      setSending(false)
    }
  }

  return <section aria-label="exact approval command" className="grid min-w-0 gap-2 border border-line-strong bg-stripe p-3">
    <div className="flex min-w-0 flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
      <h4 className="m-0 font-mono text-xs font-medium text-fg">exact approval command</h4>
      <span className="font-mono text-2xs text-muted">server-provided · sends as a normal web message</span>
    </div>
    <pre className="m-0 whitespace-pre-wrap border border-line-soft bg-canvas px-2.5 py-2 font-mono text-xs/[18px] text-fg wrap-anywhere [font-variant-ligatures:none]">
      {command}
    </pre>
    <div className="flex min-w-0 flex-wrap items-center gap-2">
      <Button className="primary" busy={sending} disabled={blocked} failed={!!sendError} aria-describedby={sendError ? sendErrorId : undefined} onClick={() => void submitCommand()}>
        {sending ? 'sending…' : 'send approval text'}
      </Button>
      <Button onClick={() => void copy()}>copy command</Button>
      {sentNotice && <Button className="ghost" onClick={onOpenThread}>open main thread</Button>}
    </div>
    <p className="m-0 font-mono text-2xs text-muted wrap-anywhere">
      {blocked ? blockReason : 'submits this exact line through the main web message path as a visible operator event; it does not change proposal state directly.'}
    </p>
    {copyStatus && <p className="m-0 font-mono text-2xs text-muted wrap-anywhere" role="status" aria-live="polite">{copyStatus}</p>}
    {sentNotice && <p className="m-0 font-mono text-2xs text-positive wrap-anywhere" role="status" aria-live="polite">{sentNotice}</p>}
    {sendError && <p id={sendErrorId} className="m-0 font-mono text-2xs text-danger wrap-anywhere">{sendError}</p>}
  </section>
}

// NM-265 S5: the operator's confirmed rollback of an applied skill or role revision. It writes through its own
// short-lived engine connection, so it works while the resident agent is broken. The confirm step replaces the button.
// A rollback cannot be canceled once sent, so the confirm step stays (with `keep it` off and Escape ignored) until it settles.
function RollbackBox({ id, revision, target, onDone }: {
  id: string; revision: number; target: string; onDone: (already: boolean) => void
}) {
  const [confirming, setConfirming] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const errorId = useId()
  const rollbacks = useOwnedWrite(() => false, { outcome: error })
  const inFlight = useRef(false)
  const confirm = useRef<HTMLButtonElement>(null)
  const start = useRef<HTMLButtonElement>(null)
  // Each disarm bumps this; the effect focuses the start button after it is committed (WebKit drops an earlier focus).
  const [disarmed, setDisarmed] = useState(0)
  const disarm = () => { setConfirming(false); setDisarmed((n) => n + 1) }
  const keep = () => {
    if (inFlight.current) return
    setError('')
    disarm()
  }
  useEffect(() => { if (confirming) confirm.current?.focus() }, [confirming])
  useEffect(() => { if (disarmed) start.current?.focus({ preventScroll: true }) }, [disarmed])

  const run = async () => {
    if (inFlight.current) return
    inFlight.current = true
    setBusy(true)
    setError('')
    try {
      const receipt = await rollbacks.run(() => rollbackImprovement(id, revision))
      setConfirming(false)
      onDone(receipt.already_rolled_back === true)
    } catch (cause) {
      const refused = failure(cause, '')
      if (refused) {
        setError(refused)
        // WebKit does not focus a pressed button: keep focus in the confirm step so Escape still leaves it.
        requestAnimationFrame(() => confirm.current?.focus({ preventScroll: true }))
      } else {
        // No answer (timeout or network): the outcome is unknown, so disarm instead of offering an instant retry.
        setError('the rollback is not confirmed. refresh the proposal to see whether it ran.')
        disarm()
      }
    } finally {
      inFlight.current = false
      setBusy(false)
    }
  }

  return <section aria-label="roll back" className="grid min-w-0 gap-2 border border-line-strong bg-stripe p-3">
    <h4 className="m-0 font-mono text-xs font-medium text-fg">roll back</h4>
    <p className="m-0 font-mono text-2xs text-muted wrap-anywhere">
      restores {target} to its exact state before r{revision}, only while the installed revision is the one this proposal applied.
    </p>
    {/* Escape leaves the confirm step the way `keep it` does, and clears an alert left after it disarmed. */}
    <div className="flex min-w-0 flex-wrap items-center gap-2" onKeyDown={(event) => {
      if (event.key !== 'Escape' || (!confirming && !error)) return
      event.preventDefault(); event.stopPropagation()
      if (confirming) keep()
      else setError('')
    }}>
      {confirming ? <>
        <Button ref={confirm} className="danger" busy={busy} failed={!!error} aria-describedby={error ? errorId : undefined} aria-label={`confirm roll back of ${id} r${revision}`}
          onClick={() => void run()}>{busy ? 'rolling back…' : 'confirm roll back'}</Button>
        <Button className="ghost" disabled={busy} aria-label={`keep ${id} r${revision}`} onClick={keep}>keep it</Button>
      </> : <Button ref={start} className="danger" aria-label={`roll back ${id} r${revision}`}
        onClick={() => { setError(''); setConfirming(true) }}>roll back r{revision}</Button>}
    </div>
    {busy && <p className="m-0 font-mono text-2xs text-muted wrap-anywhere">waiting for the engine; a sent rollback cannot be canceled.</p>}
    {error && <p id={errorId} className="m-0 font-mono text-2xs text-danger wrap-anywhere">{error}</p>}
  </section>
}

function CorrectionRow({ item, detailUrl, onOpenProposal }: {
  item: ImprovementCorrection
  detailUrl: (id: string) => string
  onOpenProposal?: (id: string) => void
}) {
  return <li data-seq={item.seq} className="grid min-w-0 gap-1.5 px-gutter py-2.5 odd:bg-stripe">
    <p className="m-0 font-mono text-sm/[20px] text-fg wrap-anywhere">{item.summary}</p>
    <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 font-mono text-2xs text-muted">
      <StatusBadge tone={item.state === 'resolved' ? 'good' : item.state === 'pending' ? 'warn' : 'neutral'}>{item.state}</StatusBadge>
      {(item.severity === 'high' || item.severity === 'critical') && <StatusBadge tone={severityTone[item.severity]}>{item.severity}</StatusBadge>}
      <Ago iso={item.event_at} />
    </div>
    <p className="m-0 font-mono text-xs/[18px] text-muted wrap-anywhere">
      <span className="text-fg">expected:</span> {item.expected}
    </p>
    <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 font-mono text-2xs text-muted">
      {item.linked_proposals.length > 0 && <span className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5">
        <span>proposals:</span>
        {item.linked_proposals.map((proposalId) => <Link key={proposalId} to={detailUrl(proposalId)}
          data-proposal={proposalId} onClick={() => onOpenProposal?.(proposalId)}
          className={inlineLink}>
          {proposalId}
        </Link>)}
      </span>}
    </div>
    <p className="m-0 font-mono text-2xs text-muted wrap-anywhere">
      {item.id} · {item.confirmed ? 'confirmed' : 'unconfirmed'} · {label(item.source)} · severity {item.severity} · {item.area} · {item.channel} · class {item.class_key} · event {item.event_id}
    </p>
  </li>
}

function TransitionRow({ row, facts }: { row: ImprovementTransition; facts: ImprovementCodeFacts | null }) {
  const revChange = row.target_revision_before || row.target_revision_after
    ? `${row.target_revision_before ?? 'none'} → ${row.target_revision_after ?? 'none'}`
    : null
  return <li className="grid min-w-0 gap-1 border-b border-line-soft px-gutter py-2 last:border-b-0 odd:bg-stripe">
    <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 font-mono text-2xs text-muted">
      <span className="font-medium text-fg">
        {row.from_state ? `${label(row.from_state)} → ${label(row.to_state)}` : label(row.to_state)}
      </span>
      <StatusBadge tone={transitionTone[row.result]}>{row.result}</StatusBadge>
      <StatusBadge tone="neutral">{row.actor}</StatusBadge>
      <span>r{row.proposal_revision}</span>
      <Ago iso={row.created_at} />
      {row.rollback_of_id != null && <span>rollback of #{row.rollback_of_id}</span>}
    </div>
    {row.detail && <p className="m-0 font-mono text-xs/[18px] text-fg wrap-anywhere">{transitionText(row.detail, facts)}</p>}
    <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-0.5 font-mono text-2xs text-muted">
      {row.operator_event_id && <span className="min-w-0 wrap-anywhere">operator event <span className="font-code">{row.operator_event_id}</span></span>}
      {row.activation_scope && <span>activates: {label(row.activation_scope)}</span>}
      {revChange && <span className="min-w-0 wrap-anywhere">target rev <span className="font-code">{revChange}</span></span>}
      {row.memory_id && <span className="min-w-0 wrap-anywhere">memory <span className="font-code">{row.memory_id}{row.memory_revision ? ` (${row.memory_revision.slice(0, 8)})` : ''}</span></span>}
      {row.pr_number != null && <span>pr #{row.pr_number}</span>}
      {row.pr_head_sha && <span className="min-w-0 wrap-anywhere">head <span className="font-code">{row.pr_head_sha}</span></span>}
      {row.review_verdict && <span>review: {row.review_verdict}</span>}
      {row.ci_state && <span>ci: {ciLabel(row.ci_state)}</span>}
      {row.head_changed_after_review && <StatusBadge tone="warn">head changed after review</StatusBadge>}
      {row.audit_id && <span className="min-w-0 wrap-anywhere">audit {row.audit_id}</span>}
    </div>
  </li>
}

function DetailSection({ title, count, children }: { title: string; count?: number; children: ReactNode }) {
  const headingId = useId()
  return <section aria-labelledby={headingId} className="grid min-w-0 gap-2">
    <div className="flex min-w-0 flex-wrap items-baseline gap-x-2 bg-toolbar px-gutter py-1.5">
      <h4 id={headingId} className="m-0 font-mono text-sm font-medium text-fg">
        {title}{count !== undefined && <> <span className="font-normal text-muted tabular-nums">{count}</span></>}
      </h4>
    </div>
    {children}
  </section>
}

function ProposalDetail({ id, onBack, onOpenThread, detailUrl, batchesUrl }: {
  id: string
  onBack: () => void
  onOpenThread: () => void
  detailUrl: (proposalId: string) => string
  batchesUrl: string
}) {
  const [attempt, setAttempt] = useState(0)
  const reread = () => setAttempt((n) => n + 1)
  const heading = useRef<HTMLHeadingElement>(null)
  const home = () => heading.current?.focus({ preventScroll: true })
  const shownRef = useRef(false)
  const { value, latest, error, cause } = useOwnedValue<ImprovementProposalDetail>(
    (signal) => readImprovementProposal(id, signal),
    `${id}-${attempt}`,
    (cause) => code(cause) === 'not_found' ? { text: `proposal ${id} was not found.`, retry: false }
      : shownRef.current ? `cannot refresh proposal ${id}.` : failure(cause, 'cannot load this proposal.'),
    { land: home },
  )
  useEffect(home, [id])
  // The rollback box goes away once the proposal reads as rolled back, so its success report lives here.
  const [notice, setNotice] = useState('')
  const noticeLine = useRef<HTMLParagraphElement>(null)
  useEffect(() => setNotice(''), [id])
  // The notice is at the top of the scroll region: bring it into view (a phone shows the box far below it).
  useEffect(() => {
    if (!notice) return
    noticeLine.current?.focus({ preventScroll: true })
    noticeLine.current?.scrollIntoView({ block: 'nearest' })
  }, [notice])

  const shown = value ?? (latest?.id === id ? latest : undefined)
  shownRef.current = !!shown
  const refreshing = !value && !error && !!shown
  const staleError = error && !!shown
  const notFound = error && code(cause) === 'not_found'

  const bar = <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 bg-toolbar px-gutter py-2">
    <Button onClick={onBack}>back to improvements</Button>
    <h3 id="improvement-detail-title" ref={heading} tabIndex={-1}
      className="m-0 min-w-0 flex-1 font-mono text-base/[21px] font-normal wrap-anywhere outline-none focus-visible:focus-indicator focus-visible:outline-offset-3 max-[700px]:order-last max-[700px]:basis-full">
      {shown ? `${shown.id} r${shown.revision} · ${shown.title}` : id}
    </h3>
    <div className="ms-auto flex shrink-0 flex-wrap items-center gap-1">
      {!notFound && <Button onClick={reread} busy={refreshing}>refresh</Button>}
    </div>
  </div>

  if (error && !shown) {
    return <>
      {bar}
      {notFound && <StateMessage message={`proposal ${id} was not found.`} action={<Button onClick={onBack}>back to improvements</Button>} />}
    </>
  }

  if (!shown) {
    return <>
      {bar}
      <StateMessage message="loading proposal…" />
    </>
  }

  const hasDiff = shown.diff !== null && shown.diff !== ''
  const hasBefore = shown.before_document !== null
  const hasAfter = shown.after_document !== null
  const facts = shown.code
  const isCode = shown.target_kind === 'code'
  // Only an approved or review-ready proposal is waiting on GitHub or a review; elsewhere a missing fact is "not read".
  const moving = shown.state === 'approved' || shown.state === 'review_ready'
  const prEnd = facts?.github ? (facts.github.outcome === 'merged' ? 'PR merged' : 'PR closed') : null
  const gateClosed = isCode && shown.code_flow_ready === false
  const blockedReason = shown.state === 'blocked' && facts?.blocked_reason ? blockedText(facts.blocked_reason, facts) : null

  return <>
    {bar}
    <div className="min-h-0 flex-1 overflow-y-auto" role="region" aria-busy={refreshing} aria-label={`proposal ${shown.id}`} tabIndex={0}>
      {staleError && <StaleBanner what={`proposal ${shown.id}`} />}
      <p ref={noticeLine} tabIndex={-1} role="status"
        className="m-0 flex min-h-target-pointer items-center px-gutter font-mono text-xs text-positive outline-none wrap-anywhere focus-visible:focus-indicator empty:hidden">
        {notice}</p>
      <div className={`grid min-w-0 gap-4 pb-6 ${refreshing ? 'opacity-60' : ''}`}>
        <div className="grid min-w-0 gap-3 px-gutter pt-3">
          <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 font-mono text-2xs text-muted">
            {/* What a reviewer approves: the state, the target, the risk, the privacy check, and the exact revision. */}
            <StatusBadge tone={proposalStateTone[shown.state]}>{label(shown.state)}</StatusBadge>
            <StatusBadge tone="neutral">{`${shown.target_kind}: ${shown.target_name}`}</StatusBadge>
            <StatusBadge tone={riskTone[shown.risk]}>{`risk: ${shown.risk}`}</StatusBadge>
            <StatusBadge tone={privacyTone[shown.privacy_check] ?? 'neutral'}>{`privacy: ${shown.privacy_check}`}</StatusBadge>
            <span>revision r{shown.revision}</span>
          </div>

          {shown.state === 'needs_revision' && <Note tone="warn" className="my-0! max-w-none! text-xs!">
            <p className="m-0">this proposal is stale or needs revision. prior approvals do not apply; review a new revision before approving.</p>
          </Note>}

          {shown.state === 'blocked_engine_feature' && <Note tone="neutral" className="my-0! max-w-none! text-xs!">
            <p className="m-0">this prompt proposal is held until the engine provides versioned home-instruction overlays.</p>
          </Note>}

          {shown.pr?.head_changed_after_review && <Note tone="warn" className="my-0! max-w-none! text-xs!">
            <p className="m-0">the pull request head changed after review. a fresh review and green checks on the current head are required before merge.</p>
          </Note>}

          <dl className="m-0 grid min-w-0 grid-cols-[max-content_minmax(0,1fr)] gap-x-4 gap-y-2 font-mono text-xs max-[700px]:grid-cols-[minmax(0,1fr)] [&_dt]:text-muted max-[700px]:[&_dd+dt]:mt-1.5">
            <dt>rationale</dt>
            <dd className="m-0 whitespace-pre-wrap text-fg wrap-anywhere">{shown.rationale}</dd>
            {shown.expected_benefit && <>
              <dt>expected benefit</dt>
              <dd className="m-0 whitespace-pre-wrap text-fg wrap-anywhere">{shown.expected_benefit}</dd>
            </>}
            {shown.risk_notes && <>
              <dt>risk notes</dt>
              <dd className="m-0 whitespace-pre-wrap text-fg wrap-anywhere">{shown.risk_notes}</dd>
            </>}
            {isCode ? <>
              <dt>rollback plan</dt>
              <dd className="m-0 text-fg wrap-anywhere">merge a revert PR on GitHub; the agent never rolls back code.</dd>
            </> : shown.rollback_plan && <>
              <dt>rollback plan</dt>
              <dd className="m-0 whitespace-pre-wrap text-fg wrap-anywhere">{shown.rollback_plan}</dd>
            </>}
            {shown.checks.length > 0 && <>
              <dt>checks</dt>
              <dd className="m-0">
                <ul className="m-0 grid list-none gap-1 p-0">
                  {shown.checks.map((check, i) => <li key={i} className="text-fg wrap-anywhere">{check}</li>)}
                </ul>
              </dd>
            </>}
            {shown.memory && <>
              <dt className="min-[701px]:leading-target-pointer pointer-coarse:min-[701px]:leading-target-coarse">memory entry</dt>
              <dd className="m-0 flex flex-wrap items-center gap-x-3 gap-y-1 text-fg wrap-anywhere">
                <span><span className="font-code">{shown.memory.entry_id}</span>{shown.memory.revision && <> · rev <span className="font-code">{shown.memory.revision.slice(0, 8)}</span></>}</span>
                <Link to="/agent?memory" className={inlineLink}>
                  open memory
                </Link>
              </dd>
            </>}
            {shown.library && <>
              <dt>{shown.target_kind === 'role' ? 'role brief' : shown.target_kind === 'prompt' ? 'learned prompt' : 'skill'}</dt>
              <dd className="m-0 text-fg wrap-anywhere">
                {shown.target_name}
              </dd>
              {shown.state === 'applied' && shown.library.activation_scope && <>
                <dt>activates</dt>
                <dd className="m-0 text-fg wrap-anywhere">{label(shown.library.activation_scope)}</dd>
              </>}
              {shown.library.activation && <>
                <dt>resident</dt>
                <dd className="m-0 text-fg wrap-anywhere">{{
                  pending: 'loads when the agent is next idle',
                  active: 'loaded',
                  failed: 'restart the agent to load it',
                }[shown.library.activation]}</dd>
              </>}
            </>}
          </dl>

          {/* The proposal's provenance and integrity facts, under its decision facts. */}
          <div className="grid min-w-0 gap-1 font-mono text-2xs text-muted wrap-anywhere">
            <span><span className="font-code">{shown.id}</span> · created <Ago iso={shown.created_at} /> · updated <Ago iso={shown.updated_at} /></span>
            {shown.base_revision && <span>base revision <span className="font-code">{shown.base_revision}</span></span>}
            {shown.content_hash && <span>content hash <span className="font-code">{shown.content_hash}</span></span>}
            {shown.library?.installed_revision && <span>installed revision <span className="font-code">{shown.library.installed_revision}</span></span>}
            {shown.batch && <span className="flex flex-wrap items-center gap-x-2 gap-y-1">
              <span>review batch <span className="font-code">{shown.batch.id}</span> ({shown.batch.slot})</span>
              <StatusBadge tone={deliveryTone[shown.batch.delivery_state]}>{shown.batch.delivery_state}</StatusBadge>
              <span>at r{shown.batch.proposal_revision} · <Ago iso={shown.batch.created_at} /></span>
              <Link to={batchesUrl} className={inlineLink}>all batches</Link>
            </span>}
          </div>

          {blockedReason && <Note tone="warn" className="my-0! max-w-none! text-xs!">
            <p className="m-0">blocked: {blockedReason}{gateClosed ? '' : ' send the approval again to retry once.'}</p>
          </Note>}
          {approvable.has(shown.state) && shown.approval_command && (gateClosed
            ? <p className="m-0 border border-line-strong bg-stripe p-3 font-mono text-xs text-fg wrap-anywhere">
              code changes cannot run yet: the agent engine is too old or the GitHub token is missing.</p>
            : <ApprovalCommandBox command={shown.approval_command} onOpenThread={onOpenThread} />)}
          {shown.state === 'applied' && shown.library?.rollback_command && <RollbackBox id={shown.id} revision={shown.revision}
            target={`${shown.target_kind} ${shown.target_name}`}
            onDone={(already) => {
              const target = `${shown.target_kind} ${shown.target_name}`
              setNotice(already
                ? `already rolled back. ${target} is at its state before r${shown.revision}.`
                : `rolled back. ${target} is restored to its state before r${shown.revision}.`)
              reread()
            }} />}
        </div>

        {shown.pr && <DetailSection title="pull request & checks">
          <dl className="m-0 grid min-w-0 grid-cols-[max-content_minmax(0,1fr)] gap-x-4 gap-y-1.5 px-gutter font-mono text-xs max-[700px]:grid-cols-[minmax(0,1fr)] [&_dt]:text-muted max-[700px]:[&_dd+dt]:mt-1.5">
            {shown.pr.number != null && <><dt>pr</dt><dd className="m-0 text-fg">#{shown.pr.number}</dd></>}
            {shown.pr.url && <>
              <dt className={PR_URL_RE.test(shown.pr.url) ? 'min-[701px]:leading-target-pointer pointer-coarse:min-[701px]:leading-target-coarse' : undefined}>url</dt>
              <dd className="m-0 text-fg wrap-anywhere">
                {PR_URL_RE.test(shown.pr.url)
                  ? <a href={shown.pr.url} target="_blank" rel="noopener noreferrer" className={`${inlineLink} wrap-anywhere`}>{shown.pr.url}</a>
                  : shown.pr.url}</dd></>}
            {shown.pr.head_sha && <><dt>head sha</dt><dd className="m-0 font-code text-fg wrap-anywhere">{shown.pr.head_sha}</dd></>}
            <dt>review</dt>
            <dd className="m-0 flex flex-wrap items-center gap-2">
              <StatusBadge tone={reviewTone(shown.pr.review_verdict)}>{shown.pr.review_verdict ?? (moving ? 'not reviewed yet' : 'not reviewed')}</StatusBadge>
              {shown.pr.head_changed_after_review && <StatusBadge tone="warn">head changed after review</StatusBadge>}
            </dd>
            <dt>ci</dt>
            <dd className="m-0"><StatusBadge tone={ciTone(shown.pr.ci_state)}>{shown.pr.ci_state ? ciLabel(shown.pr.ci_state) : moving ? 'not read yet' : 'not read'}</StatusBadge></dd>
            {facts?.github && <><dt>github</dt><dd className="m-0 text-fg wrap-anywhere">
              {facts.github.outcome === 'closed' ? 'closed without merge'
                : facts.github.merge_sha ? <>merged as <span className="font-code">{facts.github.merge_sha}</span></> : 'merged'}</dd></>}
          </dl>
        </DetailSection>}

        {facts && <DetailSection title="code change">
          <dl className="m-0 grid min-w-0 grid-cols-[max-content_minmax(0,1fr)] gap-x-4 gap-y-1.5 px-gutter font-mono text-xs max-[700px]:grid-cols-[minmax(0,1fr)] [&_dt]:text-muted max-[700px]:[&_dd+dt]:mt-1.5">
            <dt>branch</dt><dd className="m-0 text-fg wrap-anywhere">{facts.branch}</dd>
            {facts.base_sha && <><dt>base</dt><dd className="m-0 font-code text-fg wrap-anywhere">{facts.base_sha}</dd></>}
            <dt>worker</dt><dd className="m-0 text-fg">{childLine(facts.worker, prEnd)}</dd>
            {facts.reviewer && <><dt>reviewer</dt><dd className="m-0 text-fg wrap-anywhere">
              {childLine(facts.reviewer, prEnd)}{facts.reviewer.head_sha && <> · head <span className="font-code">{facts.reviewer.head_sha}</span></>}
            </dd></>}
          </dl>
          {shown.state === 'approved' && shown.pr?.ci_state === 'red' && <p className="m-0 px-gutter font-mono text-xs text-fg">
            ci is failing on the current head; push a fix to the PR branch.
          </p>}
          <p className="m-0 mt-2 px-gutter font-mono text-2xs text-muted">{shown.state === 'review_ready' ? 'merge on GitHub; ' : ''}{facts.merge_policy}</p>
        </DetailSection>}

        {(hasDiff || hasBefore || hasAfter) && <DetailSection title={shown.target_kind === 'code' && !hasDiff ? 'code brief' : 'diff & documents'}>
          <div className="grid min-w-0 gap-3 px-gutter">
            {hasDiff && <div className="grid min-w-0 gap-1">
              <WrappedDiff text={shown.diff!} />
              {shown.diff_truncated && <p className="m-0 font-mono text-2xs text-muted">diff shortened to 16 KiB for review.</p>}
            </div>}
            {hasAfter && <PlainDocument
              label={shown.target_kind === 'code' ? 'code brief' : 'proposed document'}
              text={shown.after_document!}
              truncated={shown.after_truncated}
              defaultOpen={!hasDiff} />}
            {hasBefore && <PlainDocument
              label="before document"
              text={shown.before_document!}
              truncated={shown.before_truncated} />}
          </div>
        </DetailSection>}

        <DetailSection title="evidence" count={shown.evidence.length}>
          {shown.evidence.length
            ? <>
              <ol className="m-0 list-none p-0">
                {shown.evidence.map((ev) => <CorrectionRow key={ev.id} item={ev} detailUrl={detailUrl} />)}
              </ol>
              {shown.evidence_truncated && <p className="m-0 px-gutter font-mono text-2xs text-muted">showing newest {shown.evidence.length} linked corrections.</p>}
            </>
            : <p className="m-0 px-gutter py-1 font-mono text-xs text-muted">no linked corrections for revision r{shown.revision}.</p>}
        </DetailSection>

        <DetailSection title="transitions" count={shown.transitions.length}>
          {shown.transitions.length
            ? <>
              {shown.transitions_truncated && <p className="m-0 px-gutter font-mono text-2xs text-muted">
                showing newest {shown.transitions.length} transitions (chronological){shown.transitions_next_before != null ? `; older transitions exist before #${shown.transitions_next_before}` : ''}.
              </p>}
              <ol className="m-0 list-none p-0">
                {shown.transitions.map((row) => <TransitionRow key={row.id} row={row} facts={shown.code} />)}
              </ol>
            </>
            : <p className="m-0 px-gutter py-1 font-mono text-xs text-muted">no state transitions recorded yet.</p>}
        </DetailSection>
      </div>
    </div>
  </>
}

function ProposalsTab({ filter, attempt, onFilterChange, onOpenProposal, detailUrl, returnTo, home }: {
  filter: ProposalFilter
  attempt: number
  onFilterChange: (next: ProposalFilter) => void
  onOpenProposal: (id: string) => void
  detailUrl: (id: string) => string
  returnTo: () => HTMLElement | null
  home: () => void
}) {
  const listRef = useRef<HTMLOListElement>(null)
  const [lastCounts, setLastCounts] = useState<ImprovementProposalCounts>()
  const stateParam = filter === 'all' ? undefined : filter

  const list = useOwnedPages({
    scope: `proposals:${filter}`,
    refreshKey: attempt,
    read: (before, signal) => readImprovementProposals({ state: stateParam, limit: PAGE_LIMIT, before }, signal),
    itemsOf: (page) => page.proposals,
    nextOf: (page) => page.next_before,
    seqOf: (row) => row.seq,
    describe: pageText('proposals', 'improvement proposals'),
    describeMore: moreText('proposals'),
    land: home,
  })

  useEffect(() => {
    if (list.value?.counts) setLastCounts(list.value.counts)
  }, [list.value])

  useEffect(() => {
    if (list.value || list.error) returnTo()?.focus()
  }, [list.value, list.error])

  useEffect(() => {
    if (list.landingSeq === undefined) return
    const target = listRef.current?.querySelector<HTMLElement>(`[data-seq="${list.landingSeq}"] a`)
    if (target) focusLanding(target)
    list.clearLanding()
  }, [list.landingSeq, list.clearLanding])

  const counts = list.shown?.counts ?? lastCounts

  const filterChoices: { value: ProposalFilter; label: string; count?: number }[] = [
    { value: 'all', label: 'all', count: counts?.all },
    ...improvementFilterStates.map((st) => ({ value: st, label: label(st), count: counts?.[st] })),
  ]

  return <div className="min-h-0 flex-1 overflow-y-auto" role="region" aria-busy={list.busy} aria-label="improvement proposals" tabIndex={0}>
    <div className="flex min-w-0 flex-wrap items-center gap-1 border-b border-line-soft px-gutter py-2" role="group" aria-label="filter proposals by state">
      {filterChoices.map((choice) => <Button key={choice.value} className={filterButton}
        aria-pressed={filter === choice.value}
        onClick={() => onFilterChange(choice.value)}>
        <span>{choice.label}</span>
        {choice.value !== 'all' && !!choice.count && <span className="text-muted tabular-nums">{choice.count}</span>}
      </Button>)}
    </div>

    {list.staleError && <StaleBanner what="proposals" />}

    {list.error && !list.shown
      ? null
      : !list.shown ? <StateMessage message="loading improvement proposals…" />
      : !list.items.length ? <StateMessage
        message={filter === 'all'
          ? 'no improvement proposals yet. recorded corrections appear under corrections until a batch prepares proposals.'
          : `no ${label(filter)} proposals.`}
        action={filter !== 'all' ? <Button onClick={() => { home(); onFilterChange('all') }}>show all proposals</Button> : undefined} />
      : <div className={list.refreshing ? 'opacity-60' : undefined}>
        <ol ref={listRef} className="m-0 list-none p-0">
          {list.items.map((row) => <li key={row.id} data-seq={row.seq} className="odd:bg-stripe">
            <Link to={detailUrl(row.id)} data-proposal={row.id} className={rowLink} onClick={() => onOpenProposal(row.id)}>
              {/* Title and state; a high risk or an unpassed privacy check is a reason to look first. Ids, revision,
                  target, batch, evidence, and any other risk are on the proposal itself, where it is approved. */}
              <span className="min-w-0 font-mono text-sm/[20px] text-fg wrap-anywhere">{row.title}</span>
              <span className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 font-mono text-2xs text-muted">
                <StatusBadge tone={proposalStateTone[row.state]}>{label(row.state)}</StatusBadge>
                {row.risk === 'high' && <StatusBadge tone={riskTone[row.risk]}>{`risk: ${row.risk}`}</StatusBadge>}
                {row.privacy_check !== 'passed' && <StatusBadge tone={privacyTone[row.privacy_check] ?? 'neutral'}>{`privacy: ${row.privacy_check}`}</StatusBadge>}
                <Ago iso={row.updated_at} />
              </span>
              <span className="min-w-0 font-mono text-xs/[18px] text-muted wrap-anywhere">{row.rationale}</span>
            </Link>
          </li>)}
        </ol>
        {list.nextBefore && <div className="px-gutter py-3">
          <Button busy={list.moreState === 'loading'} failed={list.moreState === 'failed'} onClick={() => void list.loadOlder()}>
            {list.moreState === 'failed' ? 'older proposals failed to load. retry' : list.moreState === 'loading' ? 'loading…' : 'load older proposals'}
          </Button>
        </div>}
      </div>}
  </div>
}

function BatchesTab({ attempt, onOpenProposal, detailUrl, returnTo, home }: {
  attempt: number
  onOpenProposal: (id: string) => void
  detailUrl: (id: string) => string
  returnTo: () => HTMLElement | null
  home: () => void
}) {
  const listRef = useRef<HTMLOListElement>(null)
  const list = useOwnedPages({
    scope: 'batches',
    refreshKey: attempt,
    read: (before, signal) => readImprovementBatches({ limit: PAGE_LIMIT, before }, signal),
    itemsOf: (page) => page.batches,
    nextOf: (page) => page.next_before,
    seqOf: (batch) => batch.seq,
    describe: pageText('batches', 'improvement batches'),
    describeMore: moreText('batches'),
    land: home,
  })

  useEffect(() => {
    if (list.value || list.error) returnTo()?.focus()
  }, [list.value, list.error])

  useEffect(() => {
    if (list.landingSeq === undefined) return
    const target = listRef.current?.querySelector<HTMLElement>(`[data-seq="${list.landingSeq}"]`)
    if (target) focusLanding(target)
    list.clearLanding()
  }, [list.landingSeq, list.clearLanding])

  return <div className="min-h-0 flex-1 overflow-y-auto" role="region" aria-busy={list.busy} aria-label="improvement batches" tabIndex={0}>
    {list.staleError && <StaleBanner what="batches" />}
    {list.error && !list.shown
      ? null
      : !list.shown ? <StateMessage message="loading improvement batches…" />
      : !list.items.length ? <StateMessage message="no improvement review batches yet." />
      : <div className={list.refreshing ? 'opacity-60' : undefined}>
        <ol ref={listRef} className="m-0 list-none p-0">
          {list.items.map((batch) => <li key={batch.id} data-seq={batch.seq} tabIndex={-1}
            className="grid min-w-0 gap-2 border-b border-line-soft px-gutter py-3 outline-none focus-visible:focus-indicator focus-visible:-outline-offset-2 odd:bg-stripe">
            {/* When it was prepared, its delivery (a badge when it went wrong), its ids, trigger, and links: one row. */}
            <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 font-mono text-2xs text-muted">
              <Ago iso={batch.created_at} />
              {(batch.delivery_state === 'failed' || batch.delivery_state === 'skipped')
                ? <StatusBadge tone={deliveryTone[batch.delivery_state]}>{`delivery: ${batch.delivery_state}`}</StatusBadge>
                : <span>delivery {batch.delivery_state}</span>}
              <span className="min-w-0 wrap-anywhere">{batch.id} · slot {batch.slot} · {label(batch.trigger_kind)}</span>
              {batch.main_event_id && <span className="min-w-0 wrap-anywhere">event {batch.main_event_id}</span>}
              {batch.activity_event_id != null && <Link to={`/activity?id=${batch.activity_event_id}`} className={inlineLink}>
                activity #{batch.activity_event_id}</Link>}
            </div>
            {batch.summary && <p className="m-0 font-mono text-xs/[18px] text-fg wrap-anywhere">{batch.summary}</p>}
            {batch.items.length > 0
              ? <ol className="m-0 grid list-none gap-1 border-s border-line-strong p-0 ps-3">
                {batch.items.map((item) => <li key={`${item.position}-${item.proposal_id}`} className="min-w-0">
                  <Link to={detailUrl(item.proposal_id)} data-proposal={item.proposal_id}
                    onClick={() => onOpenProposal(item.proposal_id)}
                    className="grid min-h-target-pointer min-w-0 content-center gap-0.5 py-1 text-fg no-underline outline-none hover:bg-hover focus-visible:focus-indicator pointer-coarse:min-h-target-coarse max-[700px]:min-h-target-coarse">
                    <span className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5 font-mono text-2xs text-muted">
                      <StatusBadge tone={proposalStateTone[item.state]}>{label(item.state)}</StatusBadge>
                      <StatusBadge tone="neutral">{`${item.target_kind}: ${item.target_name}`}</StatusBadge>
                      {item.risk === 'high' ? <StatusBadge tone={riskTone[item.risk]}>{`risk: ${item.risk}`}</StatusBadge> : <span>risk {item.risk}</span>}
                      <span className="font-code">{item.proposal_id} r{item.proposal_revision}</span>
                    </span>
                    <span className="font-mono text-xs/[18px] text-fg wrap-anywhere">{item.title}</span>
                  </Link>
                </li>)}
              </ol>
              : <p className="m-0 font-mono text-2xs text-muted">no proposals in this batch.</p>}
          </li>)}
        </ol>
        {list.nextBefore && <div className="px-gutter py-3">
          <Button busy={list.moreState === 'loading'} failed={list.moreState === 'failed'} onClick={() => void list.loadOlder()}>
            {list.moreState === 'failed' ? 'older batches failed to load. retry' : list.moreState === 'loading' ? 'loading…' : 'load older batches'}
          </Button>
        </div>}
      </div>}
  </div>
}

function CorrectionsTab({ filter, attempt, onFilterChange, onOpenProposal, detailUrl, returnTo, home }: {
  filter: CorrectionFilter
  attempt: number
  onFilterChange: (next: CorrectionFilter) => void
  onOpenProposal: (id: string) => void
  detailUrl: (id: string) => string
  returnTo: () => HTMLElement | null
  home: () => void
}) {
  const listRef = useRef<HTMLOListElement>(null)
  const stateParam = filter === 'all' ? undefined : filter

  const list = useOwnedPages({
    scope: `corrections:${filter}`,
    refreshKey: attempt,
    read: (before, signal) => readImprovementCorrections({ state: stateParam, limit: PAGE_LIMIT, before }, signal),
    itemsOf: (page) => page.corrections,
    nextOf: (page) => page.next_before,
    seqOf: (item) => item.seq,
    describe: pageText('corrections', 'recorded corrections'),
    describeMore: moreText('corrections'),
    land: home,
  })

  useEffect(() => {
    if (list.value || list.error) returnTo()?.focus()
  }, [list.value, list.error])

  useEffect(() => {
    if (list.landingSeq === undefined) return
    const target = listRef.current?.querySelector<HTMLElement>(`[data-seq="${list.landingSeq}"]`)
    if (target) {
      target.tabIndex = -1
      focusLanding(target)
    }
    list.clearLanding()
  }, [list.landingSeq, list.clearLanding])

  const filterChoices: { value: CorrectionFilter; label: string }[] = [
    { value: 'all', label: 'all' },
    ...improvementCorrectionStates.map((st) => ({ value: st, label: st })),
  ]

  return <div className="min-h-0 flex-1 overflow-y-auto" role="region" aria-busy={list.busy} aria-label="recorded corrections" tabIndex={0}>
    <div className="flex min-w-0 flex-wrap items-center gap-1 border-b border-line-soft px-gutter py-2" role="group" aria-label="filter corrections by state">
      {filterChoices.map((choice) => <Button key={choice.value} className={filterButton}
        aria-pressed={filter === choice.value}
        onClick={() => onFilterChange(choice.value)}>
        {choice.label}
      </Button>)}
    </div>

    {list.staleError && <StaleBanner what="corrections" />}

    {list.error && !list.shown
      ? null
      : !list.shown ? <StateMessage message="loading recorded corrections…" />
      : !list.items.length ? <StateMessage
        message={filter === 'all' ? 'no recorded corrections yet.' : `no ${filter} corrections.`}
        action={filter !== 'all' ? <Button onClick={() => { home(); onFilterChange('all') }}>show all corrections</Button> : undefined} />
      : <div className={list.refreshing ? 'opacity-60' : undefined}>
        <ol ref={listRef} className="m-0 list-none p-0">
          {list.items.map((item) => <CorrectionRow key={item.id} item={item} detailUrl={detailUrl} onOpenProposal={onOpenProposal} />)}
        </ol>
        {list.nextBefore && <div className="px-gutter py-3">
          <Button busy={list.moreState === 'loading'} failed={list.moreState === 'failed'} onClick={() => void list.loadOlder()}>
            {list.moreState === 'failed' ? 'older corrections failed to load. retry' : list.moreState === 'loading' ? 'loading…' : 'load older corrections'}
          </Button>
        </div>}
      </div>}
  </div>
}

export function AgentImprovements({ onClose }: { onClose: () => void }) {
  const params = useUrlParams()
  const navigate = useNavigate()
  const rawOpen = params.get('improvements') ?? ''
  const openProposal = PROPOSAL_ID_RE.test(rawOpen) ? rawOpen : null
  const rawTab = params.get('tab')
  const tab: Tab = rawTab === 'batches' || rawTab === 'corrections' ? rawTab : 'proposals'
  const rawState = params.get('state')
  const filter: ProposalFilter = rawState && (improvementFilterStates as readonly string[]).includes(rawState)
    ? (rawState as ImprovementFilterState)
    : 'all'
  const rawCState = params.get('cstate')
  const correctionFilter: CorrectionFilter = rawCState && (improvementCorrectionStates as readonly string[]).includes(rawCState)
    ? (rawCState as ImprovementCorrectionState)
    : 'all'

  const [attempt, setAttempt] = useState(0)
  const heading = useRef<HTMLHeadingElement>(null)
  const opener = useRef<string | null>(null)
  const home = () => heading.current?.focus({ preventScroll: true })

  usePanelLanding(() => { if (!openProposal) home() })

  useEffect(() => {
    if (openProposal) opener.current = openProposal
  }, [openProposal])

  const returnTo = () => {
    const target = opener.current
    opener.current = null
    if (!target) return null
    return document.querySelector<HTMLAnchorElement>(`[data-proposal="${CSS.escape(target)}"]`) ?? heading.current
  }

  const detailUrl = (proposalId: string) => improvementsUrl({ proposal: proposalId, tab, state: filter, cstate: correctionFilter })
  const backToList = () => navigate(improvementsUrl({ tab, state: filter, cstate: correctionFilter }), { replace: true })
  const setTab = (next: Tab) => navigate(improvementsUrl({ tab: next, state: filter, cstate: correctionFilter }), { replace: true })
  const setFilter = (next: ProposalFilter) => navigate(improvementsUrl({ tab: 'proposals', state: next, cstate: correctionFilter }), { replace: true })
  const setCorrectionFilter = (next: CorrectionFilter) => navigate(improvementsUrl({ tab: 'corrections', state: filter, cstate: next }), { replace: true })

  const tabs: { value: Tab; label: string }[] = [
    { value: 'proposals', label: 'proposals' },
    { value: 'batches', label: 'batches' },
    { value: 'corrections', label: 'corrections' },
  ]

  return <section className="flex min-h-0 flex-1 flex-col" aria-labelledby="agent-improvements-title">
    <div className={`flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-1 bg-toolbar px-gutter py-2 ${openProposal ? 'hidden' : ''}`}>
      <h2 id="agent-improvements-title" ref={heading} tabIndex={-1}
        className="m-0 font-mono text-base/[21px] font-normal outline-none focus-visible:focus-indicator focus-visible:outline-offset-3">
        improvements
      </h2>
      <div className="flex flex-wrap items-center gap-1">
        <Button onClick={() => setAttempt((n) => n + 1)}>refresh</Button>
        <Button onClick={onClose}>back to main agent</Button>
      </div>
    </div>

    {openProposal
      ? <ProposalDetail
        key={openProposal}
        id={openProposal}
        onBack={backToList}
        onOpenThread={onClose}
        detailUrl={detailUrl}
        batchesUrl={improvementsUrl({ tab: 'batches', state: filter, cstate: correctionFilter })} />
      : <>
        <div className="flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-1 border-b border-line-strong bg-canvas px-gutter py-1.5">
          <div className="flex min-w-0 flex-wrap items-center gap-1" role="group" aria-label="improvements view">
            {tabs.map((item) => <Button key={item.value} className={filterButton}
              aria-pressed={tab === item.value}
              onClick={() => setTab(item.value)}>
              {item.label}
            </Button>)}
          </div>
          <Link to="/agent?memory" className={`${linkButton} ghost`}>memory</Link>
        </div>
        {tab === 'proposals'
          ? <ProposalsTab
            filter={filter}
            attempt={attempt}
            onFilterChange={setFilter}
            onOpenProposal={(id) => { opener.current = id }}
            detailUrl={detailUrl}
            returnTo={returnTo}
            home={home} />
          : tab === 'batches'
            ? <BatchesTab
              attempt={attempt}
              onOpenProposal={(id) => { opener.current = id }}
              detailUrl={detailUrl}
              returnTo={returnTo}
              home={home} />
            : <CorrectionsTab
              filter={correctionFilter}
              attempt={attempt}
              onFilterChange={setCorrectionFilter}
              onOpenProposal={(id) => { opener.current = id }}
              detailUrl={detailUrl}
              returnTo={returnTo}
              home={home} />}
      </>}
  </section>
}
