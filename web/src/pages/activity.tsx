import { useAgentContextRef } from '../AgentContextRef'
import { type KeyboardEvent as KeyEvent, type ReactNode, useEffect, useId, useMemo, useReducer, useRef, useState } from 'react'
import { type LoaderFunctionArgs, type ShouldRevalidateFunctionArgs, Link, useLoaderData } from 'react-router'
import { ListDetail, ListMore } from '../ListDetail'
import { highlightStyle, languageOf } from '../Code'
import { CodeBlock, Markdown } from '../Markdown'
import type { DiffLine } from '../highlight'
import { textWorker, usePrefetchTextWorker, useTextWorker } from '../textWorker'
import type { MarkdownProps } from '../Markdown'
import { Ago, Time } from '../Time'
import { readJson } from '../api'
import { Button, buttonStyle, type ChoiceOption, Glyph as FileGlyph, Icon, PageHeader, SearchField, Select, metaStyle, Facts as ContentFacts, ReadingHeading, readingStyle, StatusBadge } from '../ui'
import { kindOfName } from './artifactsApi'
import { kindLabel as label } from '../activityKinds'
import { assertPageBoardContext, boardKindTone, hasPageBoardHeading, PageBoardDetail, pageBoardSubject, type PageBoardContext } from './activityPageBoardDetail'
import { isArcRef, isComment, priorities as ticketPriorities, statuses, type Comment, type Status, type Ticket } from './tasksApi'
import { statusName } from './tasksFilters'
import { TicketComment, TicketDescription, TicketIdentity } from './ticketContext'
import { setUrlParams, useUrlParams, useUrlSearch } from '../urlParams'

// The artifacts preview loads with the first uploaded file opened, not with this page. Not React.lazy: Suspense holds
// the first reveal for ~300 ms, and the file's own fetch would wait for it.
let preview: typeof import('../ArtifactPreview') | null | undefined
const loadPreview = () => import('../ArtifactPreview').then((module) => (preview = module))

const sourceNames = ['github', 'linear', 'neenmachine', 'slack'] as const
type SourceName = typeof sourceNames[number]
// Sources every server reports; slack arrives with NM-305 S12, so an older server omits it.
const requiredSources: readonly SourceName[] = ['github', 'linear', 'neenmachine']
type Source = {
  name: SourceName
  status: 'ok' | 'failed' | 'not_configured' | 'never'
  last_polled_at: string | null
  last_success_at: string | null
  error: string | null
}
type Sources = { sources: Source[]; kinds: Record<SourceName, string[]> }
// Ingested events can come from any host source, not only the polled ones.
type Activity = {
  id: number; source: string; kind: string; title: string; url: string | null
  scope: string | null; actor: string | null; occurred_at: string
}
type EventPage = { events: Activity[]; next: string | null }

const keyActivity = 'key'
const operational = 'operational'
const operationalSource = 'neenmachine'
const operationalKinds = ['run_failed', 'service_down', 'doctor_failed', 'backup_stale']


// Small status glyphs, colored the way GitHub and Linear color the same states.
type Shape = 'pr' | 'merge' | 'circle' | 'half' | 'done' | 'failed' | 'comment' | 'person' | 'commit' | 'tag' | 'up' | 'down' | 'file' | 'dot'
const glyphs: Record<string, [Shape, string]> = {
  pr_opened: ['pr', 'text-positive'], pr_reopened: ['pr', 'text-positive'], pr_merged: ['merge', 'text-purple'], pr_closed: ['pr', 'text-danger'],
  review: ['comment', 'text-muted'], comment: ['comment', 'text-muted'], issue_opened: ['circle', 'text-positive'], issue_created: ['circle', 'text-muted'],
  issue_assigned: ['person', 'text-muted'], issue_state: ['half', 'text-warning'], issue_closed: ['done', 'text-purple'],
  push: ['commit', 'text-muted'], create: ['commit', 'text-muted'], release: ['tag', 'text-muted'], deploy: ['up', 'text-positive'],
  run_failed: ['failed', 'text-danger'], service_down: ['down', 'text-danger'], service_up: ['up', 'text-positive'], disk_low: ['down', 'text-orange'],
  doctor_failed: ['failed', 'text-danger'], doctor_ok: ['done', 'text-positive'], backup_stale: ['failed', 'text-danger'], backup_ok: ['done', 'text-positive'],
  ci_failed: ['failed', 'text-danger'], ci_fixed: ['done', 'text-positive'],
  artifact_uploaded: ['file', 'text-muted'],
  ticket_created: ['circle', 'text-positive'], ticket_status_changed: ['half', 'text-warning'],
  ticket_commented: ['comment', 'text-muted'], project_deleted: ['failed', 'text-danger'],
  page_published: ['file', 'text-positive'], page_updated: ['file', 'text-muted'],
  page_restored: ['file', 'text-positive'], page_noted: ['comment', 'text-muted'],
}
const stroke = { fill: 'none', stroke: 'currentColor', strokeWidth: 1.5, strokeLinecap: 'round', strokeLinejoin: 'round' } as const
const shapes: Record<Shape, ReactNode> = {
  pr: <g {...stroke}><circle cx="4.5" cy="4" r="1.5" /><circle cx="4.5" cy="12" r="1.5" /><circle cx="11.5" cy="12" r="1.5" /><path d="M4.5 5.5v5M11.5 10.5v-4A1.5 1.5 0 0 0 10 5H7.5M9 3.5 7.5 5 9 6.5" /></g>,
  merge: <g {...stroke}><circle cx="4.5" cy="4" r="1.5" /><circle cx="4.5" cy="12" r="1.5" /><circle cx="11.5" cy="9" r="1.5" /><path d="M4.5 5.5v5M4.5 5.5C4.5 8 6.5 9 10 9" /></g>,
  circle: <circle cx="8" cy="8" r="5.5" {...stroke} />,
  half: <><circle cx="8" cy="8" r="5.5" {...stroke} /><path d="M8 4.5a3.5 3.5 0 0 1 0 7Z" fill="currentColor" /></>,
  done: <><circle cx="8" cy="8" r="6.25" fill="currentColor" /><path d="M5.5 8.25 7.25 10l3.25-3.5" {...stroke} stroke="var(--color-canvas)" /></>,
  failed: <><circle cx="8" cy="8" r="6.25" fill="currentColor" /><path d="M6 6l4 4M10 6l-4 4" {...stroke} stroke="var(--color-canvas)" /></>,
  comment: <path d="M2.75 3.25h10.5v7H7.5l-3 2.5v-2.5H2.75Z" {...stroke} />,
  person: <g {...stroke}><circle cx="8" cy="5.5" r="2.5" /><path d="M3 13.5c.5-2.5 2.5-3.75 5-3.75s4.5 1.25 5 3.75" /></g>,
  commit: <g {...stroke}><circle cx="8" cy="8" r="2.5" /><path d="M1.5 8h4M10.5 8h4" /></g>,
  tag: <g {...stroke}><path d="M2.5 2.5h5.25l6 6-5.25 5.25-6-6Z" /><circle cx="5.5" cy="5.5" r=".5" /></g>,
  up: <path d="M8 13V3M4 7l4-4 4 4" {...stroke} />,
  down: <path d="M8 3v10M4 9l4 4 4-4" {...stroke} />,
  file: <path d="M4 1.75h5l3 3v9.5H4ZM9 1.75v3h3" {...stroke} />,
  dot: <circle cx="8" cy="8" r="2.5" fill="currentColor" />,
}

const isSourceName = (source: string): source is SourceName => (sourceNames as readonly string[]).includes(source)

function Glyph({ source, kind, title }: { source: string; kind: string; title?: string }) {
  // A source without its own glyphs gets the neutral dot.
  if (!isSourceName(source)) return <svg className="shrink-0 text-muted" viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">{shapes.dot}</svg>
  // An uploaded file shows its type, with the artifacts list's glyphs.
  if (kind === 'artifact_uploaded' && title) return <FileGlyph name={kindOfName(displayTitle({ kind, title }))} />
  const boardTone = source === 'neenmachine' ? boardKindTone(kind) : undefined
  if (boardTone) return <span className={`inline-flex shrink-0 ${boardTone}`} aria-hidden="true"><Icon name="board" /></span>
  const [shape, tone] = source === 'linear' && kind === 'issue_closed' ? ['done', 'text-indigo'] as const : glyphs[kind] ?? ['dot', 'text-muted']
  return <svg className={`shrink-0 ${tone}`} viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">{shapes[shape]}</svg>
}

function timestamp(value: unknown): value is string {
  return typeof value === 'string' && Number.isFinite(Date.parse(value))
}

function loadEvents(query: string, signal: AbortSignal, before?: string): Promise<EventPage> {
  const params = new URLSearchParams(query)
  if (before) params.set('before', before)
  return fetch(`/activity/api/events?${params}`, { signal, cache: 'no-store' }).then(response =>
    readJson<EventPage>(response, body =>
      (body?.next === null || (typeof body?.next === 'string' && body.next.length > 0)) &&
      Array.isArray(body.events) && body.events.every((event: Activity) =>
        Number.isInteger(event?.id) && typeof event.source === 'string' && event.source.length > 0 &&
        typeof event.title === 'string' && (event.url === null || typeof event.url === 'string') &&
        timestamp(event.occurred_at)),
    ),
  )
}

// Rows that a fresh first page puts in front of the loaded rows (newest first). When the fresh page
// does not reach the loaded rows (a burst of new events), the older loaded rows are dropped.
export function mergeNewest(fresh: EventPage, loaded: EventPage): EventPage {
  const last = fresh.events.at(-1)
  if (!last || !fresh.next) return fresh
  const lastAt = Date.parse(last.occurred_at)
  const tail = loaded.events.filter(event => {
    const at = Date.parse(event.occurred_at)
    return at < lastAt || (at === lastAt && event.id < last.id)
  })
  return tail.length === 0 || tail.length === loaded.events.length ? fresh : { events: [...fresh.events, ...tail], next: loaded.next }
}

// The cursor of the next older page to load while a linked event is not in the loaded rows, or undefined to stop:
// at the end, while loading, on an error, after 10 pages (the event is filtered out or deleted), or once the last row
// is older than the event (`at`, known when its detail has loaded; an equal time can still be on the next page).
export function seekMore({ selected, page, pending, failed, at, pages }: {
  selected: string | null; page?: EventPage; pending: boolean; failed: boolean; at?: string; pages: number
}) {
  if (!selected || !page?.next || pending || failed || pages >= 10 || page.events.some(({ id }) => String(id) === selected)) return
  if (at && Date.parse(page.events.at(-1)!.occurred_at) < Date.parse(at)) return
  return page.next
}

// The list for `query`. `shown` is the loaded page and the query it belongs to: while a new query loads, the last
// query's rows stay on screen until the new first page replaces them. A response for another query is dropped, so an
// old query can never replace a newer one.
export type TimelineState = {
  query: string
  shown?: { query: string; page: EventPage }
  pending: { before?: string } | null
  failed: boolean
}
export type TimelineAction =
  | { type: 'query'; query: string }
  | { type: 'load'; before?: string }
  | { type: 'loaded'; query: string; before?: string; page: EventPage }
  | { type: 'failed'; query: string }
  | { type: 'refreshed'; query: string; page: EventPage }

export function timeline(state: TimelineState, action: TimelineAction): TimelineState {
  const current = state.shown?.query === state.query ? state.shown.page : undefined
  switch (action.type) {
    case 'query': return action.query === state.query ? state : { ...state, query: action.query, pending: {}, failed: false }
    // `failed` stays until a load succeeds, so the retry button stays (busy) while it retries.
    case 'load': return { ...state, pending: { before: action.before } }
    case 'loaded': return action.query !== state.query ? state : {
      ...state, pending: null, failed: false,
      shown: { query: action.query, page: action.before && current ? { ...action.page, events: [...current.events, ...action.page.events] } : action.page },
    }
    // A failed new query drops the last query's rows: they do not match the filters on screen.
    case 'failed': return action.query !== state.query ? state : { ...state, pending: null, failed: true, shown: current && state.shown }
    case 'refreshed': return action.query !== state.query || !current ? state : { ...state, shown: { query: state.query, page: mergeNewest(action.page, current) } }
  }
}

export function timelineProgress(state: TimelineState) {
  const page = state.shown?.query === state.query ? state.shown.page : undefined
  const firstPagePending = state.pending !== null && state.pending.before === undefined
  const queryReplacing = state.shown !== undefined && state.shown.query !== state.query && firstPagePending && !state.failed
  return {
    page,
    firstPagePending,
    queryReplacing,
    delayedQueryKey: queryReplacing ? state.query : null,
    showInitialFooter: !state.shown && !!state.pending && !state.failed,
  }
}

export function isListedForCurrentQuery(state: Pick<TimelineState, 'query' | 'shown'>, item: unknown) {
  return state.shown?.query === state.query && item !== undefined
}

async function loadSources(signal: AbortSignal) {
  const response = await fetch('/activity/api/sources', { signal, cache: 'no-store' })
  const body = await readJson<Sources>(response, body =>
    Array.isArray(body?.sources) && sourceNames.every(name => {
      const source = body.sources.find((row: unknown) => (row as Source | null)?.name === name)
      if (!source) return !requiredSources.includes(name) && body.kinds?.[name] === undefined
      return ['ok', 'failed', 'not_configured', 'never'].includes(source.status) &&
        (source.last_polled_at === null || timestamp(source.last_polled_at)) &&
        Array.isArray(body.kinds?.[name]) && body.kinds[name].every((kind: unknown) => typeof kind === 'string')
    }),
  )
  // Only the known sources, in the page's order; an omitted optional source has no kinds.
  const sources = sourceNames.flatMap(name => body.sources.filter(row => row.name === name))
  return { ...body, sources, kinds: Object.fromEntries(sourceNames.map(name => [name, body.kinds[name] ?? []])) as Sources['kinds'] }
}

// Keep a kind under a compatible source, or fall back to key activity.
export function kindUnder(source: string, kind: string) {
  const scope = kind === operational ? operationalSource : kind.includes(':') ? kind.split(':')[0] : ''
  return !source || !scope || scope === source ? kind : keyActivity
}

// The filters in the URL, with unknown values read as the default, and the events query they make.
export function readFilters(params: URLSearchParams, kinds: Sources['kinds'], defaultQuery: string) {
  const source = sourceNames.find(name => name === params.get('source')) ?? ''
  const wanted = params.get('kind')
  const kind = kindUnder(source, wanted === 'all' || wanted === operational || sourceNames.some(name => kinds[name]?.some(value => wanted === `${name}:${value}`)) ? wanted! : keyActivity)
  const q = params.get('q') ?? ''
  const query = new URLSearchParams(kind === keyActivity ? defaultQuery : '')
  const [kindSource, individualKind] = kind.split(':')
  if (kind === operational) {
    query.set('source', operationalSource)
    query.set('kind', operationalKinds.join(','))
  } else if (individualKind) {
    query.set('source', kindSource)
    query.set('kind', individualKind)
  } else if (source) query.set('source', source)
  if (q) query.set('q', q)
  return { source: kind === operational ? operationalSource : source, kind, q, query: query.toString() }
}

export async function loader({ request: { signal, url } }: LoaderFunctionArgs) {
  const metadata = await loadSources(signal)
  // Slack is every message of every channel: it has its own source filter, not key activity.
  const keyKinds = [...new Set(sourceNames.filter(name => name !== 'slack').flatMap(name => metadata.kinds[name].filter(kind =>
    name !== 'github' || (kind !== 'push' && kind !== 'create'),
  )))].join(',')
  const defaultQuery = new URLSearchParams({ kind: keyKinds }).toString()
  const { query } = readFilters(new URL(url).searchParams, metadata.kinds, defaultQuery)
  const initial = await loadEvents(query, signal)
  return { ...metadata, initial, initialQuery: query, defaultQuery }
}

// Selection and filters live in the URL but are handled on the page: only a new visit or a retry reloads.
export function shouldRevalidate({ currentUrl, nextUrl, defaultShouldRevalidate }: ShouldRevalidateFunctionArgs) {
  return currentUrl.pathname === nextUrl.pathname && currentUrl.search !== nextUrl.search ? false : defaultShouldRevalidate
}

// A failed poll shows one short line per source above the list; its reason and last success sit behind
// the quiet diagnostics entry, in a bounded box, so long errors never squeeze the list. Retry only reads the sources again.
function SourceFailures({ sources, retrying, readFailed, onRetry }: { sources: Source[]; retrying: boolean; readFailed: boolean; onRetry: () => void }) {
  const failed = sources.filter(source => source.status === 'failed')
  if (!failed.length) return null
  return <section className="mb-2 grid shrink-0 gap-0.5 font-mono text-2xs" aria-label="source status">
    <div role="alert" className="grid gap-0.5">
      {failed.map(({ name }) => <p key={name} className="m-0 truncate"><strong className="font-medium text-danger">{name} poll failed</strong></p>)}
    </div>
    <details className="group">
      <summary className="flex w-fit list-none flex-wrap items-center gap-x-2 cursor-pointer text-muted pointer-coarse:min-h-target-coarse max-[700px]:min-h-target-coarse [&::-webkit-details-marker]:hidden before:inline-block before:content-['›'] group-open:before:rotate-90">
        source diagnostics
        {readFailed && <span role="status" className="text-danger">could not read sources</span>}
      </summary>
      <div className="mt-1 grid max-h-[18dvh] gap-1 overflow-auto border border-line-strong px-3 py-1">
        <Button className="ghost w-fit max-[700px]:min-h-target-coarse" busy={retrying} onClick={onRetry}>{retrying ? 'retrying…' : 'retry'}</Button>
        {failed.map(({ name, error, last_success_at }) => <p key={name} className="m-0 wrap-anywhere">
          <strong className="font-medium">{name}</strong>: {error ?? 'unknown error'}. last success: {last_success_at ? <Ago iso={last_success_at} /> : 'never'}.
        </p>)}
      </div>
    </details>
  </section>
}
const StatusDot = ({ source }: { source: Source }) => <i className={`size-[6px] rounded-full ${source.status === 'ok' ? 'bg-positive' : source.status === 'failed' ? 'bg-danger' : 'bg-muted'}`} aria-hidden="true" />
function pollText({ status, last_polled_at }: Source): ReactNode {
  if (status === 'failed') return <strong className="text-danger">failed</strong>
  if (status === 'not_configured') return 'not configured'
  return last_polled_at ? <>polled <Ago iso={last_polled_at} /></> : 'not polled yet'
}

const dayFormat = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', year: 'numeric' })
const clock = new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit' })

function dayLabel(iso: string) {
  const day = new Date()
  const today = dayFormat.format(day)
  day.setDate(day.getDate() - 1)
  const label = dayFormat.format(new Date(iso))
  return label === today ? 'today' : label === dayFormat.format(day) ? 'yesterday' : label
}

// The glyph says "uploaded"; the file name alone tells upload rows apart.
function displayTitle({ kind, title }: Pick<Activity, 'kind' | 'title'>) {
  return kind === 'artifact_uploaded' && title.startsWith('uploaded ') ? title.slice(9) : title
}

// The server builds item links (GitHub) or takes them from Linear; past 2 048 characters one is not parsed.
function itemHref(url: string | null) {
  if (!url || url.length > 2048) return null
  try {
    const parsed = new URL(url, window.location.origin)
    if (parsed.protocol === 'https:' || parsed.protocol === 'http:') return parsed.href
  } catch { /* Missing or invalid item links leave the title as text. */ }
  return null
}

// The detail endpoint's reply: the stored event, plus the current upstream content when it has one.
type Text = string | null
type Count = number | null
type Body = { body: Text }
type PrFile = { filename: Text; previous_filename?: Text; status: Text; additions: Count; deletions: Count; patch: Text; patch_truncated: boolean }
type TicketContext = {
  type: 'neenmachine_ticket'; url: string
  ticket: Pick<Ticket, 'key' | 'title' | 'status' | 'priority' | 'project' | 'arc' | 'body'>
  change: { type: 'status'; before: Status | null; after: Status }
    | { type: 'comment'; comment_id: string } | { type: 'other'; label: string }
  comments: (Comment & { event: boolean })[]
}

const ticketKinds = new Set(['ticket_created', 'ticket_status_changed', 'ticket_commented'])
const ticketHref = (url: unknown): url is string => typeof url === 'string' && /^\/tasks\?view=tickets&project=([A-Z][A-Z0-9]{1,9})&id=\1-[1-9][0-9]{0,18}$/.test(url)

function isTicketContext(value: any, event: Activity): value is TicketContext {
  const { ticket, change, comments } = value
  return ticketHref(value.url) && value.url === event?.url && event.source === 'neenmachine' && ticketKinds.has(event.kind) &&
    'string' === typeof ticket?.key && typeof ticket.title === 'string' && typeof ticket.body === 'string' &&
    statuses.includes(ticket.status) && ticketPriorities.includes(ticket.priority) &&
    typeof ticket.project?.id === 'string' && 'string' === typeof ticket.project.key && typeof ticket.project.name === 'string' &&
    (ticket.arc === null || isArcRef(ticket.arc)) &&
    (change?.type === 'status' ? (change.before === null || statuses.includes(change.before)) && statuses.includes(change.after)
      : change?.type === 'comment' ? typeof change.comment_id === 'string' : change?.type === 'other' && typeof change.label === 'string') &&
    Array.isArray(comments) && comments.length <= 2000 &&
    comments.every(comment => isComment(comment) && typeof comment.event === 'boolean')
}

const githubProblems = {
  rate_limit: 'GitHub rate limit reached.', missing: 'It may have been deleted or is no longer visible.',
  access: 'GitHub did not grant access.', upstream: 'GitHub did not return this part of the preview.',
} as const

type GitHubParent = Body & {
  context: { type: 'pr' | 'issue'; number: number; title: string; url: string }
  state: 'open' | 'closed' | 'merged'; author: Text
  checks: { total: number; passed: number; failed: number; pending: number; other: number; truncated: boolean } | null
  reviews: { total: Count; approved: number; changes_requested: number; commented: number; dismissed: number; truncated: boolean } | null
  conversation: { items: (Body & { id: string; author: Text; created_at: Text; state: Text; event: boolean })[] } | null
  problems: Partial<Record<'checks' | 'reviews' | 'review_count' | 'conversation' | 'files', keyof typeof githubProblems>>
}

function isGitHubParent(value: any, event: Activity | null): value is GitHubParent {
  const { context, checks, reviews, conversation, problems } = value
  const text = (v: unknown) => v === null || typeof v === 'string'
  const body = (v: any) => v && text(v.body)
  const count = (v: unknown) => typeof v === 'number' && Number.isSafeInteger(v) && v >= 0
  const summary = (v: any, keys: string[]) => v && keys.every(key => count(v[key])) && typeof v.truncated === 'boolean'
  return event?.source === 'github' && context && (context.type === 'issue' || context.type === 'pr') &&
    count(context.number) && typeof context.title === 'string' && typeof context.url === 'string' &&
    context.url === event.url?.split('#')[0] && ['open', 'closed', 'merged'].includes(value.state) && text(value.author) && body(value) &&
    (checks === null || summary(checks, ['total', 'passed', 'failed', 'pending', 'other'])) &&
    (reviews === null || (summary(reviews, ['approved', 'changes_requested', 'commented', 'dismissed']) && (reviews.total === null || count(reviews.total)))) &&
    (conversation === null || (Array.isArray(conversation?.items) && conversation.items.length <= 2000 &&
      conversation.items.every((item: any) => body(item) && typeof item.id === 'string' && text(item.author) && text(item.state) &&
        (item.created_at === null || timestamp(item.created_at)) && typeof item.event === 'boolean'))) &&
    problems && typeof problems === 'object' && Object.values(problems).every(reason => typeof reason === 'string' && Object.hasOwn(githubProblems, reason)) &&
    (value.type !== 'github_pr' || ((value.files === null || (Array.isArray(value.files) && value.files.length <= 20)) &&
      typeof value.files_truncated === 'boolean' && Array.isArray(value.labels)))
}

type Detail =
  | TicketContext
  | PageBoardContext
  | GitHubParent & { type: 'github_parent' }
  | GitHubParent & {
    type: 'github_pr'; head: Text; base: Text; created_at: Text; merged_at: Text; closed_at: Text
    labels: string[]; files: PrFile[] | null; files_truncated: boolean
  }
  | {
    type: 'github_push'; url: string; commits_truncated: boolean
    commits: { sha: Text; message: Text; message_truncated: boolean; author: Text }[]
  }
  | { type: 'github_create'; url: string; ref: Text }
  | Body & { type: 'github_release'; url: string; tag: Text; name: Text }
  | {
    type: 'linear_issue'; url: string; identifier: Text; title: Text; state: Text; assignee: Text; priority: Count
    labels: string[]; project: Text; cycle: Text; cycle_number: Count; description: Text
    comments: (Body & { author: Text; created_at: Text })[]
  }
  | { type: 'neenmachine'; revision: Text; run_error: Text; service: Text; disk_free_pct: number | null; artifact_id: Text }
type DetailReply = { event: Activity | null; detail: Detail | null; error: string | null; status?: number }

// Fetched details for this page session, so going back to a row shows it at once. Errors are not kept.
const details = new Map<string, DetailReply>()
// When the last detail request was scheduled; a quick change after it means a held or repeated key.
let lastRequest = -Infinity

function EventPanel({ id, item }: { id: string; item?: Activity }) {
  const [reply, setReply] = useState<DetailReply | 'loading' | 'failed'>(details.get(id) ?? 'loading')
  const [attempt, setAttempt] = useState(0)
  const [retrying, setRetrying] = useState(false)
  useEffect(() => {
    if (details.has(id)) return
    const controller = new AbortController()
    // A click or deep link fetches at once. A change within 150 ms of the last one (held keys) waits 150 ms,
    // so moving through rows does not send an upstream request for each row.
    const now = performance.now()
    const wait = now - lastRequest < 150 ? 150 : 0
    lastRequest = now
    const timer = window.setTimeout(() => void fetch(`/activity/api/events/${encodeURIComponent(id)}/detail`, {
      signal: controller.signal, cache: 'no-store',
    }).then(async response => {
      const body = await response.json()
      if (!(body && typeof body === 'object' && (body.event === null || (typeof body.event?.kind === 'string' &&
        typeof body.event.title === 'string' && timestamp(body.event.occurred_at))) && (body.error === null || typeof body.error === 'string') &&
        (body.detail === null || typeof body.detail?.type === 'string'))) throw new Error('unexpected response')
      if ((body.detail?.type === 'neenmachine_ticket' && !isTicketContext(body.detail, body.event)) ||
        (response.ok && body.event?.source === 'neenmachine' && ticketKinds.has(body.event.kind) && body.detail?.type !== 'neenmachine_ticket')) throw new Error('unexpected ticket context')
      assertPageBoardContext(body.detail, body.event, response.ok)
      if (['github_parent', 'github_pr'].includes(body.detail?.type) && !isGitHubParent(body.detail, body.event)) throw new Error('unexpected GitHub context')
      if (controller.signal.aborted) return
      if (response.ok && !body.error) details.set(id, body)
      setReply({ ...body, status: response.status })
    }).catch(() => {
      if (!controller.signal.aborted) setReply('failed')
    }).finally(() => { if (!controller.signal.aborted) setRetrying(false) }), wait)
    return () => {
      window.clearTimeout(timer)
      controller.abort()
    }
  }, [id, attempt])

  const event = (typeof reply === 'object' && reply.event) || item
  useAgentContextRef('activity', event?.id, event?.title)
  const artifact = event?.kind === 'artifact_uploaded'
  const ticketEvent = event?.source === 'neenmachine' && ticketKinds.has(event.kind)
  const pageBoard = pageBoardSubject(event)
  const parent = typeof reply === 'object' && reply.detail?.type === 'neenmachine_ticket' ? reply.detail : null
  const openTicket = ticketEvent && ticketHref(event?.url) ? <p><Link data-primitive="" data-ui="button" className={`${buttonStyle} button pointer-coarse:min-h-target-coarse min-h-target-pointer min-w-target-pointer pointer-coarse:min-w-target-coarse`} to={event.url}>open ticket</Link></p> : null
  // Fetch the preview code while the detail loads.
  useEffect(() => void (artifact && loadPreview().catch(() => {})), [artifact])
  // An uploaded file opens in artifacts from its preview instead.
  const href = event && !artifact ? itemHref(event.url) : null
  const gitDetail = typeof reply === 'object' && (reply.detail?.type === 'github_parent' || reply.detail?.type === 'github_pr') ? reply.detail : null
  const gitObject = event?.source === 'github' && href ? /^https:\/\/github\.com\/[^/]+\/[^/]+\/(pull|issues)\/[1-9]\d*(?:#.*)?$/.exec(href)?.[1] : null
  const gitName = gitObject === 'pull' ? 'pull request' : 'issue'
  const title = gitDetail ? `#${gitDetail.context.number} ${gitDetail.context.title}` : event?.title
  const retry = <Button className="ghost max-[700px]:h-target-coarse" busy={retrying} onClick={() => {
    setRetrying(true)
    setAttempt(attempt + 1)
  }}>{retrying ? 'retrying…' : 'retry'}</Button>
  const kindLine = event && <p className="mx-0 mt-0 mb-[8px] flex items-center gap-[8px] font-mono text-2xs font-medium text-muted min-[701px]:min-h-[28px] min-[701px]:mt-[-34px] min-[701px]:pr-[36px]"><Glyph source={event.source} kind={event.kind} />{label(event.kind)}</p>
  const fileId = artifact && typeof reply === 'object' && !reply.error && reply.status !== 404 && reply.detail?.type === 'neenmachine' && reply.detail.artifact_id
  // The shared summary supplies the destination once it knows the file's current folder.
  const openArtifact = artifact && typeof event.url === 'string' && /^\/artifacts\/[0-9a-f]{32}$/.test(event.url)
    ? <p><Link data-primitive="" data-ui="button" className={`${buttonStyle} button min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`} to={event.url}>open in artifacts</Link></p> : null
  return <Surface busy={reply === 'loading' || retrying}>
    {kindLine}
    {parent || artifact || hasPageBoardHeading(reply) ? <p>{title}</p> : <h2>{title ?? 'activity event'}</h2>}
    {gitDetail && event?.title !== title && event?.title !== gitDetail.context.title && <p className="mt-1 mb-0 text-muted">{event?.title}</p>}
    {!event && reply !== 'loading' && <p className="text-muted">this event is not in the loaded list.</p>}
    {event && <p className={`${metaStyle} mt-1.5 mb-0 mx-0 font-mono text-2xs`}>
      <span>{event.source}</span>
      {event.actor && <span>{event.actor}</span>}
      {event.scope && <span>{event.scope}</span>}
      <Time iso={event.occurred_at} />
    </p>}
    {event && <p className="mt-1 mb-0"><Link className="inline-flex min-h-target-pointer items-center font-mono text-2xs text-muted underline decoration-line-strong underline-offset-[.2em] hover:decoration-current pointer-coarse:min-h-target-coarse"
      to={`/agent?${new URLSearchParams({ watchers: '', source: event.source, kind: event.kind })}`}>watchers for this kind</Link></p>}
    {!parent && openTicket}
    {!fileId && openArtifact}
    {gitDetail && <p className={`${metaStyle} mt-1 mb-0 mx-0 font-mono text-2xs`}><span>current {gitName}</span><span>{gitDetail.state}</span><span>{gitDetail.author ?? 'unknown author'}</span></p>}
    {!ticketEvent && !pageBoard && event && href && <p className="mt-3 mb-0"><a className={`inline-flex min-h-target-pointer items-center font-mono text-xs text-fg underline decoration-line-strong underline-offset-[.2em] hover:decoration-current${gitObject ? ' pointer-coarse:min-h-target-coarse' : ''}`} href={gitObject ? href.split('#')[0] : href} target="_blank" rel="noreferrer noopener">
      {gitObject ? `open ${gitName} on GitHub` : event.source === 'github' || event.source === 'linear' ? `open on ${event.source}` : 'open'}<span aria-hidden="true"> ↗</span>
    </a></p>}
    {pageBoard && <PageBoardDetail subject={pageBoard} reply={reply} retry={retry} />}
    {!pageBoard && (reply === 'loading' ? <p className="text-muted" role="status">{!item ? 'finding event…' : ticketEvent ? 'loading ticket context…' : 'loading details…'}</p>
      : typeof reply === 'object' && reply.status === 413 ? <p role="alert">content is too large to display safely.</p>
      : ticketEvent && (reply === 'failed' || reply.error) ?
        (typeof reply === 'object' && reply.status === 404 && reply.event
          ? <div><h3 className="mx-0 mt-7 mb-2 text-[1rem]">ticket unavailable</h3><p className="text-muted">it may be deleted, in trash, or no longer visible.</p></div>
          : typeof reply === 'object' && reply.status === 404
            ? <p className="text-muted">activity event not found.</p>
            : <p role="alert">could not load the ticket context. {retry}</p>)
      : reply === 'failed' ? <p role="alert">details are unavailable. {retry}</p>
      // A missing event (404) has no event to retry; provider errors (403, 502, 503) can pass on a later try.
      : reply.status === 404 && artifact ? <p className="text-muted">activity event not found.</p>
      : reply.status === 404 && gitObject ? <div><h3 className="mx-0 mt-7 mb-2 text-[1rem]">{gitName} unavailable</h3><p className="text-muted">it may have been deleted or is no longer visible.</p></div>
      : reply.status === 403 && reply.error === 'GitHub denied access to this object' ? <p className="text-muted">GitHub denied access to this {gitName}.</p>
      : reply.error ? <p role="alert">details are unavailable: {reply.error.toLowerCase()}.{reply.event && <> {retry}</>}</p>
      : fileId ? <Uploaded id={fileId} fallbackLink={openArtifact} />
      : artifact ? <p className="text-muted">no artifact preview is available for this event.</p>
      : parent ? <TicketParent detail={parent} link={openTicket} />
      : reply.detail ? <DetailView detail={reply.detail} markdown={{
        repo: event?.source === 'github' ? event.scope ?? undefined : undefined, event: id, itemUrl: href ?? undefined,
      }} />
      : <p className="text-muted">no details for this event.</p>)}
  </Surface>
}

function Surface({ busy, children }: { busy: boolean; children: ReactNode }) {
  // File diffs can use the full panel width without changing the measure of reading content.
  return <article className="event-detail min-w-0 wrap-anywhere [&_.button:not([role=tab])]:mt-2" aria-busy={busy}>
    {children}
  </article>
}

function FullBleed({ children }: { children: ReactNode }) {
  return <div className="-mx-4 min-[701px]:-mx-7">{children}</div>
}

function TicketParent({ detail: { ticket, change, comments }, link }: { detail: TicketContext; link: ReactNode }) {
  return <div className="mt-6 wrap-anywhere">
    <TicketIdentity ticket={ticket} project={<span>{ticket.project.name}</span>} />
    <h2>{ticket.title}</h2>
    <p className={`${metaStyle} mt-[.35rem] mb-0 mx-0 text-(length:--text-2xs)`}><span>current ticket</span><span className="inline-block px-[6px] text-muted text-2xs font-medium no-underline whitespace-nowrap">{statusName(ticket.status)}</span>
      {ticket.arc && <span className="inline-block px-[6px] text-muted text-2xs font-medium no-underline whitespace-nowrap">{ticket.arc.title}</span>}
    </p>
    {link}
    {change.type !== 'comment' && <section className="mt-6 bg-selected px-4 py-3 [&>:last-child]:mb-0">
      <h3 className="mx-0 mt-0 mb-1.5 font-mono text-2xs text-muted">event change</h3>
      <p>{change.type === 'other' ? change.label : change.before
        ? <>{statusName(change.before)} <span aria-label="to">→</span> {statusName(change.after)}</>
        : <>status changed to {statusName(change.after)}</>}</p>
    </section>}
    <section className="mt-6">
      <ReadingHeading as="h3">description</ReadingHeading>
      <TicketDescription body={ticket.body} />
    </section>
    <section className="mt-6">
      <ReadingHeading as="h3">comments</ReadingHeading>
      {comments.length === 0 && <p className="text-muted">no comments yet.</p>}
      {comments.length > 0 && <ol className={streamStyle}>{comments.map(comment => <li key={comment.id}>
        <TicketComment comment={comment} className={streamEntry(comment.event)} label={comment.event ? 'event comment' : undefined} />
      </li>)}</ol>}
    </section>
  </div>
}

function StatRow({ rows }: { rows: [string, ReactNode][] }) {
  const shown = rows.filter(([, value]) => value !== null && value !== undefined && value !== false && value !== '')
  return <ContentFacts rows={shown} />
}

// Provider dates are text; show them in local time when they parse.
function when(text: Text) {
  return text && (timestamp(text) ? <Time iso={text} /> : text)
}

type Context = Omit<MarkdownProps, 'text'>

function Prose({ text, empty, markdown }: { text: Text; empty: string; markdown: Context }) {
  return text ? <Markdown text={text} {...markdown} /> : <p className={`${readingStyle} text-muted`}>{empty}</p>
}

// The worker splits the patch and highlights each line (see diffLines); until it answers, or when it
// cannot, the patch shows as plain text.
function Diff({ filename, patch, language }: { filename: Text; patch: string; language?: string }) {
  const lines = useTextWorker<DiffLine[]>((done) => textWorker.diff(patch, language, done), patch, language)
  return <CodeBlock className="diff px-0! focus-visible:-outline-offset-2 [&>code>span]:block [&>code>span]:px-4" role="region" label={`${filename ?? 'unnamed file'} diff`}>
    <code>{lines ? lines.map(({ kind, text, html }, n) => <span key={n} className={`${kind ?? 'context'}${kind === 'add' ? ' text-code-added bg-[color-mix(in_srgb,var(--color-code-added)_14%,transparent)]' : kind === 'del' ? ' text-code-deleted bg-[color-mix(in_srgb,var(--color-code-deleted)_14%,transparent)]' : kind === 'hunk' ? ' text-[color:color-mix(in_srgb,var(--color-code-dim),var(--color-code-fg)_32%)]' : ''}`}>
      {html ? <>{text[0]}<span className={highlightStyle} dangerouslySetInnerHTML={{ __html: html }} /></> : text || ' '}
    </span>) : <span>{patch}</span>}</code>
  </CodeBlock>
}

const binary = /\.(png|jpe?g|gif|webp|avif|heic|ico|bmp|tiff?|pdf|zip|gz|tgz|bz2|xz|7z|jar|woff2?|ttf|otf|eot|mp3|mp4|m4a|mov|webm|wav|ogg|flac|wasm|so|dylib|dll|exe|bin|db|sqlite3?|pyc)$/i

// Why GitHub sent no patch, as far as the counts and name tell (only the name's last 100 characters are read).
function noPatch({ filename, status, additions, deletions }: PrFile) {
  if (filename && binary.test(filename.slice(-100))) return status === 'renamed' ? 'renamed binary file.' : 'binary file.'
  if (status === 'renamed' && additions === 0 && deletions === 0) return 'renamed without changes.'
  if (additions === 0 && deletions === 0) return status === 'added' || status === 'removed' ? 'empty file.' : 'no changes in this file.'
  return 'diff too large to show.'
}

function Counts({ file }: { file: PrFile }) {
  return <span className="whitespace-nowrap"><span className="text-added">+{file.additions ?? '?'}</span> <span className="text-deleted">−{file.deletions ?? '?'}</span></span>
}

const priorities = ['none', 'urgent', 'high', 'medium', 'low']
const reviewTone = (state: string) => state === 'approved' ? 'good' : state === 'changes_requested' ? 'bad' : 'neutral'
const streamStyle = 'm-0 list-none border-l border-line-strong pl-3 [&>li+li]:mt-2'
const streamEntry = (event?: boolean) => event ? 'border border-line-strong bg-selected px-3 py-2 [&>:last-child]:mb-0' : 'border-t border-line-soft pt-2'
const external = { target: '_blank', rel: 'noreferrer noopener' }

// The PR panel's view, from `?tab=`; anything else is the description.
export const prTab = (params: URLSearchParams) => params.get('tab') === 'files' ? 'files' : 'description'
const prTabs = ['description', 'files'] as const

// Description and files as tabs. `?tab=files` keeps the files view in links, reload and history:
// a click adds a history entry and arrow keys replace it, like row selection.
function PrDetail({ detail, markdown }: { detail: Extract<Detail, { type: 'github_pr' }>; markdown: Context }) {
  const tab = prTab(useUrlParams())
  const id = useId()
  const buttons = useRef<Record<string, HTMLButtonElement | null>>({})
  const show = (name: typeof prTabs[number], replace: boolean) => void setUrlParams({ tab: name === 'files' ? name : null }, { push: !replace })
  const onKeyDown = (event: KeyEvent<HTMLDivElement>) => {
    const index = prTabs.indexOf(tab)
    const to = { ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: prTabs.length - 1 }[event.key]
    if (to === undefined) return
    event.preventDefault()
    const name = prTabs[(to + prTabs.length) % prTabs.length]
    buttons.current[name]?.focus()
    if (name !== tab) show(name, true)
  }
  const files = detail.files?.length ?? 0
  return <>
    <div role="tablist" className="sticky top-(--sticky-bar) z-1 mt-2 mb-0 box-border flex h-(--pr-tabs-height) gap-[4px] border-b border-line-soft bg-canvas py-[6px]" aria-label="pull request" onKeyDown={onKeyDown}>
      {prTabs.map(name => <Button key={name} ref={button => { buttons.current[name] = button }}  role="tab"
        id={`${id}-${name}`} className="ghost max-[700px]:h-target-coarse" aria-selected={name === tab} aria-controls={name === tab ? `${id}-panel` : undefined}
        tabIndex={name === tab ? 0 : -1} onClick={() => name !== tab && show(name, false)}>
        {name === 'files' ? <>files <span className="text-muted">{detail.files_truncated ? `${files}+` : detail.files === null ? null : files}</span></> : name}
      </Button>)}
    </div>
    <div role="tabpanel" tabIndex={0} id={`${id}-panel`} aria-labelledby={`${id}-${tab}`}>
      {tab === 'description' ? <>
        <StatRow rows={[
          ['branch', detail.head && detail.base && <code>{detail.head} → {detail.base}</code>],
          ['opened', when(detail.created_at)], ['merged', when(detail.merged_at)],
          ['closed', !detail.merged_at && when(detail.closed_at)], ['labels', detail.labels.join(', ')],
        ]} />
        <GitHubContext detail={detail} markdown={markdown} />
      </> : detail.files === null ? <p className="text-muted">files are unavailable. {problem(detail, 'files')}</p> : <>
        {files === 0 && <p className="text-muted">no changed files.</p>}
        {files > 3 && <ul className="mt-4 mx-0 mb-0 list-none rounded-control border border-line-soft p-0 text-(length:--text-2xs)" aria-label="changed files">{detail.files.map((file, n) => <li key={n} className="not-first:border-t not-first:border-line-soft">
          <a className="flex min-h-target-pointer items-center gap-[12px] px-[10px] no-underline focus-visible:outline-offset-[-2px] hover:bg-hover active:bg-selected active:text-fg active:duration-0 pointer-coarse:min-h-target-coarse" href={`#${id}-file-${n}`} onClick={event => {
            event.preventDefault()
            const section = document.getElementById(`${id}-file-${n}`)
            section?.scrollIntoView({ block: 'start' })
            section?.focus({ preventScroll: true })
          }}><span className="min-w-0 flex-1 wrap-anywhere text-left font-mono text-2xs">{file.filename ?? 'unnamed file'}</span><Counts file={file} /></a>
        </li>)}</ul>}
        <FullBleed>{detail.files.map((file, n) => <section key={n} id={`${id}-file-${n}`} tabIndex={-1} className="diff-file mt-5 focus-visible:focus-indicator focus-visible:-outline-offset-2">
          <h3 className="m-0 flex flex-wrap items-center gap-x-3 gap-y-1 border-y border-line-strong bg-toolbar px-4 py-2 font-mono text-2xs font-normal">
            <code className="min-w-0 wrap-anywhere">{file.previous_filename && <>{file.previous_filename} → </>}{file.filename ?? 'unnamed file'}</code>
            {file.status && <span className="text-muted">{file.status}</span>}
            <Counts file={file} />
          </h3>
          {file.patch ? <Diff filename={file.filename} patch={file.patch} language={languageOf(file.filename)} /> : <p className="m-0 px-4 py-2 text-muted">{noPatch(file)}</p>}
          {file.patch_truncated && <p className="m-0 px-4 py-2 text-muted">diff cut at 300 lines.</p>}
        </section>)}</FullBleed>
        {(detail.files_truncated || detail.files.some(file => file.patch_truncated || !file.patch)) && <p>
          {detail.files_truncated && 'showing the first 20 files. '}open the pull request to see the full diff.
        </p>}
      </>}
    </div>
  </>
}

function Uploaded({ id, fallbackLink }: { id: string; fallbackLink: ReactNode }) {
  const [module, setModule] = useState(preview)
  useEffect(() => void (module === undefined && loadPreview().then(setModule, () => setModule(null))), [module])
  if (module === null) return <>{fallbackLink}<p role="alert">cannot load the preview. reload the page.</p></>
  // Standalone previews have bounded code/table regions. Here the Activity panel owns scroll.
  return module ? <div className="[&_.preview_:is(pre,[role=region])]:max-h-none [&_.preview_:is(pre,[role=region])]:overflow-visible">
    <module.ArtifactSummary id={id} head={fallbackLink} />
  </div> : <>{fallbackLink}<p className="text-muted" role="status">loading preview…</p></>
}

function problem(detail: GitHubParent, section: keyof GitHubParent['problems']) {
  const reason = detail.problems[section]
  return reason && githubProblems[reason]
}

function GitHubContext({ detail, markdown }: { detail: GitHubParent; markdown: Context }) {
  const { context, checks, reviews, conversation } = detail
  const reviewEvent = markdown.itemUrl?.includes('#pullrequestreview-')
  const parentMarkdown = { ...markdown, itemUrl: context.url }
  return <div className="mt-6 wrap-anywhere">
    <section className="mt-6">
      <ReadingHeading as="h3">description</ReadingHeading>
      <Prose text={detail.body} empty="no description." markdown={parentMarkdown} />
    </section>
    {context.type === 'pr' && <section className="mt-6">
      <ReadingHeading as="h3">checks and reviews</ReadingHeading>
      <StatRow rows={[
        ['checks', checks ? checks.total === 0 ? 'no check runs.' : <div className="flex flex-wrap gap-1">
          <StatusBadge tone="good">{checks.passed} passed</StatusBadge>
          <StatusBadge tone="warn">{checks.pending} pending</StatusBadge>
          <StatusBadge tone="bad">{checks.failed} failed</StatusBadge>
          {checks.other > 0 && <StatusBadge>{checks.other} neutral or skipped</StatusBadge>}
          {checks.truncated && <span className="w-full text-muted">showing {checks.passed + checks.pending + checks.failed + checks.other} of {checks.total}</span>}
        </div> : <>checks unavailable. {problem(detail, 'checks')}</>],
        ['reviews', reviews ? reviews.total === 0 ? 'no reviews yet.' : <div className="flex flex-wrap gap-1">
          <StatusBadge tone="good">{reviews.approved} approved</StatusBadge>
          <StatusBadge tone="bad">{reviews.changes_requested} changes requested</StatusBadge>
          <StatusBadge>{reviews.commented} commented</StatusBadge>
          {reviews.dismissed > 0 && <StatusBadge>{reviews.dismissed} dismissed</StatusBadge>}
          {reviews.truncated && <span className="w-full text-muted">based on at most the first 20 reviews{reviews.total !== null && ` of ${reviews.total}`}. {problem(detail, 'review_count')}</span>}
        </div> : <>reviews unavailable. {problem(detail, 'reviews')}</>],
      ]} />
    </section>}
    <section className="mt-6">
      <ReadingHeading as="h3">{reviewEvent ? 'reviews' : markdown.itemUrl?.includes('#discussion_r') ? 'inline comments' : 'comments'}</ReadingHeading>
      {(conversation === null || problem(detail, 'conversation')) && <p className="text-muted">conversation unavailable. {problem(detail, 'conversation')}</p>}
      {conversation?.items.length === 0 && <p className="text-muted">{reviewEvent ? 'no reviews to show.' : 'no comments yet.'}</p>}
      {!!conversation?.items.length && <ol className={streamStyle}>{conversation.items.map(item => <li key={item.id}>
        <article className={streamEntry(item.event)}>
          <p className={`${metaStyle} mt-[.35rem] mb-0 mx-0 text-(length:--text-2xs)`}>
            {item.event && <strong>{reviewEvent ? 'event review' : 'event comment'}</strong>}
            <span>{item.author ?? 'unknown author'}</span>{item.created_at && <Time iso={item.created_at} />}
            {item.state && <StatusBadge tone={reviewTone(item.state)}>{item.state.replaceAll('_', ' ')}</StatusBadge>}
          </p>
          <Prose text={item.body} empty="no text." markdown={item.event ? markdown : parentMarkdown} />
        </article>
      </li>)}</ol>}
    </section>
  </div>
}

function DetailView({ detail, markdown }: { detail: Detail; markdown: Context }) {
  switch (detail.type) {
    case 'github_pr': return <PrDetail detail={detail} markdown={markdown} />
    case 'github_parent': return <GitHubContext detail={detail} markdown={markdown} />
    case 'github_push': return <>
      {detail.commits.length === 0 && <p className="text-muted">no commits returned.</p>}
      <ul className="mt-5 mx-0 mb-0 list-none p-0">{detail.commits.map((commit, n) => <li key={n} className="border-t border-line-soft py-[.3rem] wrap-anywhere">
        {commit.sha && markdown.repo ? <a href={`https://github.com/${markdown.repo}/commit/${commit.sha}`} {...external}><code>{commit.sha.slice(0, 7)}</code></a>
          : <code>{commit.sha?.slice(0, 7) ?? '???????'}</code>} {commit.message?.slice(0, 200).split('\n')[0] ?? ''}
        {commit.message_truncated && <span className="text-muted"> (message cut)</span>}
        {commit.author && <span className="text-muted"> · {commit.author}</span>}
      </li>)}</ul>
      {detail.commits_truncated && <p className="text-muted">some commits are not shown. open on GitHub for the full range.</p>}
    </>
    case 'github_create': return <StatRow rows={[['ref', detail.ref && <code>{detail.ref}</code>]]} />
    case 'github_release': return <>
      <StatRow rows={[['tag', detail.tag && <code>{detail.tag}</code>], ['name', detail.name]]} />
      <Prose text={detail.body} empty="no release notes." markdown={markdown} />
    </>
    case 'linear_issue': return <>
      <StatRow rows={[
        ['issue', detail.identifier], ['title', detail.title], ['state', detail.state], ['assignee', detail.assignee ?? 'unassigned'],
        ['priority', detail.priority !== null && (priorities[detail.priority] ?? detail.priority)], ['labels', detail.labels.join(', ')],
        ['project', detail.project], ['cycle', detail.cycle ?? (detail.cycle_number !== null && `cycle ${detail.cycle_number}`)],
      ]} />
      <Prose text={detail.description} empty="no description." markdown={markdown} />
      {detail.comments.length > 0 && <ReadingHeading as="h3">comments</ReadingHeading>}
      {detail.comments.map((comment, n) => <section key={n} className="mt-4 border-t border-line-soft pt-3">
        <p className={`${metaStyle} mt-[.35rem] mb-0 mx-0 text-(length:--text-2xs)`}><span>{comment.author ?? 'someone'}</span>{when(comment.created_at)}</p>
        <Prose text={comment.body} empty="no text." markdown={markdown} />
      </section>)}
    </>
    case 'neenmachine': return <StatRow rows={[
      ['service', detail.service], ['revision', detail.revision && <code>{detail.revision}</code>],
      ['error', detail.run_error], ['free disk', detail.disk_free_pct !== null && `${detail.disk_free_pct}%`],
    ]} />
  }
}

// The footer button: none while the first page loads, then show older, its load, a retry, and none at the end.
function moreState(page: EventPage | undefined, pending: boolean, failed: boolean) {
  if (pending) return page || failed ? 'loading' : 'done'
  if (failed) return page ? 'older activity is unavailable.' : 'activity is unavailable.'
  return page?.next ? 'idle' : 'done'
}

// Show a delayed cue only after the exact non-null key has remained current for `delayMs`.
// Any key change or null hides immediately and cancels the prior timer.
function useDelayedKey(key: string | null, delayMs = 150) {
  const [visibleKey, setVisibleKey] = useState<string | null>(null)
  useEffect(() => {
    if (key === null) {
      setVisibleKey(null)
      return
    }
    setVisibleKey(current => current === key ? current : null)
    const timer = window.setTimeout(() => setVisibleKey(key), delayMs)
    return () => window.clearTimeout(timer)
  }, [key, delayMs])
  return key !== null && visibleKey === key
}

// `tick` changes once a minute while the page is visible: the newest rows are fetched again and put
// in front of the loaded ones, so selection and scroll stay.
function useTimeline(query: string, initial: EventPage | undefined, tick: number) {
  const [state, dispatch] = useReducer(timeline, null, () => ({ query, shown: initial && { query, page: initial }, pending: initial ? null : {}, failed: false }))
  const refreshed = useRef(tick)
  if (state.query !== query) {
    // The new query's first page is fetched now: the next refresh waits for the next tick.
    refreshed.current = tick
    dispatch({ type: 'query', query })
  }
  const { pending } = state
  const { page, delayedQueryKey, showInitialFooter } = timelineProgress(state)

  useEffect(() => {
    if (tick === refreshed.current || !page || pending) return
    refreshed.current = tick
    const controller = new AbortController()
    // A failed refresh keeps the loaded rows; the next tick tries again.
    void loadEvents(state.query, controller.signal).then(fresh => dispatch({ type: 'refreshed', query: state.query, page: fresh }), () => {})
    return () => controller.abort()
  }, [tick, state.query, page, pending])

  useEffect(() => {
    if (!pending) return
    const controller = new AbortController()
    const { query } = state
    void loadEvents(query, controller.signal, pending.before).then(next => {
      if (!controller.signal.aborted) dispatch({ type: 'loaded', query, before: pending.before, page: next })
    }).catch(() => {
      if (!controller.signal.aborted) dispatch({ type: 'failed', query })
    })
    return () => controller.abort()
  }, [state.query, pending])

  return { state, dispatch, page, delayedQueryKey, showInitialFooter }
}

function Timeline({ state, dispatch, page, showInitialFooter, onClear }: {
  state: TimelineState
  dispatch: (action: TimelineAction) => void
  page?: EventPage
  showInitialFooter: boolean
  onClear?: () => void
}) {
  const { query, pending, failed, shown } = state
  const loadMore = () => dispatch({ type: 'load', before: page?.next ?? undefined })

  // Same rows for a selection move, so the list does not redo its rows and day groups.
  const items = useMemo(() => shown?.page.events.map(event => ({ ...event, id: String(event.id) })) ?? [], [shown?.page.events])

  // A link to an event below the loaded rows: load older pages until its row is in the list, so the row shows selected
  // and j/k go on from it.
  const selected = useUrlParams().get('id')
  const seek = useRef({ id: selected, pages: 0 })
  useEffect(() => {
    if (seek.current.id !== selected) seek.current = { id: selected, pages: 0 }
    const before = seekMore({ selected, page, pending: !!pending, failed, at: selected ? details.get(selected)?.event?.occurred_at : undefined, pages: seek.current.pages })
    if (!before) return
    seek.current.pages++
    dispatch({ type: 'load', before })
  }, [selected, page, pending, failed, dispatch])
  const footer = <>
    {showInitialFooter && <p className="list-note m-0 px-gutter py-3 text-muted" role="status">loading activity…</p>}
    <ListMore label="show older" loading={page ? 'loading older activity…' : 'loading activity…'} onLoad={loadMore} more={moreState(page, !!pending, failed)} />
  </>
  return <>
    {page && page.events.length === 0 ? <p className="list-note m-0 px-gutter py-3 text-muted" role="status">
      {onClear ? <>no activity matches.{' '}<button type="button" className="min-h-target-coarse bg-transparent px-[.35rem] py-3 text-muted [font:inherit] underline decoration-line-strong underline-offset-[.2em] cursor-pointer touch-manipulation hover:enabled:text-fg hover:enabled:decoration-current active:enabled:text-fg disabled:no-underline disabled:cursor-progress" onClick={onClear}>clear filters</button></>
        : query ? 'no activity matches. try a different search or filter.' : 'no activity yet. events appear here after a source polls.'}
    </p> : <ListDetail
      // A new query's rows start at the top; the last query's rows stay, dimmed, until they arrive. The list is there
      // while the first page loads or fails too, so its footer (and focus on its retry) stays when the rows arrive.
      key={shown?.query ?? state.query} busy={!!shown && shown.query !== state.query}
      items={items}
      group={event => dayLabel(event.occurred_at)}
      renderGroupHeader={name => <h2 className="group-label sticky top-0 z-[2] m-0 flex h-(--group-label-height) items-center gap-2 bg-toolbar px-4 font-mono text-sm font-semibold">{name}</h2>}
      // The glyph is decoration; screen readers hear the kind word instead.
      title={event => <><Glyph source={event.source} kind={event.kind} title={event.title} /><span className="sr-only">{label(event.kind)}: </span><span className="row-title min-w-0 wrap-anywhere font-mono text-md/[1.35]">
        {displayTitle(event)}
      </span></>}
      meta={event => <>
        <span className="cell wrap-anywhere text-end font-mono text-2xs text-muted w-auto max-w-52 pr-[16px] [@media(max-width:700px)]:hidden [@container(max-width:560px)]:hidden">{event.scope ?? event.source}</span>
        <time className="cell wrap-anywhere text-end text-(length:--text-2xs) text-muted time [@container(max-width:300px)]:hidden w-[4.75rem]" dateTime={event.occurred_at}>{clock.format(new Date(event.occurred_at))}</time>
      </>}
      href={event => itemHref(event.url)}
      panel={(id, event) => <EventPanel key={id} id={id} item={isListedForCurrentQuery(state, event) && event ? { ...event, id: Number(id) } : undefined} />}
    >{footer}</ListDetail>}
  </>
}

export function Component() {
  const { sources: loadedSources, kinds, initial, initialQuery, defaultQuery } = useLoaderData<typeof loader>()
  // Filters and search live in the URL, so a reload or a shared link keeps them. Changing one closes the panel.
  const { source, kind, q, query: filter } = readFilters(useUrlParams(), kinds, defaultQuery)
  const setFilter = (changes: Record<string, string | null>) => void setUrlParams({ ...changes, id: null, tab: null })
  const [search, setSearch] = useUrlSearch({ drop: ['id', 'tab'], trim: true })
  usePrefetchTextWorker()

  // Quiet refresh: once a minute while the tab is visible, and at once when it comes back after that.
  const [tick, setTick] = useState(0)
  useEffect(() => {
    let last = Date.now()
    const refresh = () => {
      if (document.hidden || Date.now() - last < 55_000) return
      last = Date.now()
      setTick(tick => tick + 1)
    }
    const timer = window.setInterval(refresh, 60_000)
    document.addEventListener('visibilitychange', refresh)
    return () => {
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', refresh)
    }
  }, [])
  const [sources, setSources] = useState(loadedSources)
  const [sourcesAttempt, setSourcesAttempt] = useState(0)
  const [sourcesRetrying, setSourcesRetrying] = useState(false)
  // A failed read keeps the last known sources; after a manual retry it says so in the diagnostics entry.
  const [sourcesReadFailed, setSourcesReadFailed] = useState(false)
  const manualRetry = useRef(false)
  useEffect(() => {
    if (!tick && !sourcesAttempt) return
    const controller = new AbortController()
    void loadSources(controller.signal).then(body => {
      setSources(body.sources)
      setSourcesReadFailed(false)
    }, () => {
      if (!controller.signal.aborted && manualRetry.current) setSourcesReadFailed(true)
    }).finally(() => {
      if (controller.signal.aborted) return
      manualRetry.current = false
      setSourcesRetrying(false)
    })
    return () => controller.abort()
  }, [tick, sourcesAttempt])
  const retrySources = () => {
    manualRetry.current = true
    setSourcesReadFailed(false)
    setSourcesRetrying(true)
    setSourcesAttempt(attempt => attempt + 1)
  }

  const filterBar = useRef<HTMLDivElement>(null)
  const timelineState = useTimeline(filter, filter === initialQuery ? initial : undefined, tick)
  const showUpdatingCue = useDelayedKey(timelineState.delayedQueryKey)
  const hasFilterClear = !!(source || kind !== keyActivity)

  // The source menu carries each source's poll status, so it stays reachable on a phone.
  const sourceOptions: ChoiceOption[] = [{ value: '', label: 'all sources' }, ...sources.map(row =>
    ({ value: row.name, label: row.name, icon: <StatusDot source={row} />, hint: pollText(row) }))]
  // One source shows only its kinds; all sources group them, so "comment" says whose it is.
  const kindOptions: ChoiceOption[] = [{ value: keyActivity, label: 'key activity' }, { value: 'all', label: 'all kinds' },
    ...(!source || source === operationalSource ? [{ value: operational, label: 'operational issues', hint: operationalKinds.map(label).join(' · ') }] : []),
    // A source that is not configured shows only the kind a URL already picked, so the chip names it.
    ...sources.filter(({ name }) => !source || name === source).flatMap(({ name, status }) =>
      kinds[name].filter(value => status !== 'not_configured' || kind === `${name}:${value}`).map(value => ({ value: `${name}:${value}`, label: label(value), group: source ? undefined : name, icon: <Glyph source={name} kind={value} /> })))]

  return <main className="activity mx-auto box-border flex h-full w-full max-w-data flex-col px-[48px] pt-6 max-[900px]:px-5 max-[700px]:pt-3 [&>.list-detail]:min-h-0 [&>.list-detail]:flex-1
    [&>.list-detail>.list-column]:h-full [&>.list-detail>.list-column]:overflow-auto
    [&_.list-column]:[--group-label-height:44px] [&_.rows>.row]:min-h-[47px] [&_.rows>.row]:grid-cols-[minmax(0,1fr)] [&_.rows>.row:nth-child(odd):not([data-current],[data-picked])]:bg-stripe [@media(hover:hover)_and_(pointer:fine)]:[&_.rows>.row:not([data-current],[data-picked]):hover]:bg-hover [&_.rows>.row>[data-id]]:min-h-[47px] [&_.rows>.row>[data-id]]:min-w-0 [&_.rows>.row>[data-id]]:py-2
    [--pr-tabs-height:calc(var(--spacing-target-pointer)+13px)] pointer-coarse:[--pr-tabs-height:calc(var(--spacing-target-coarse)+13px)] max-[700px]:[--pr-tabs-height:calc(var(--spacing-target-coarse)+13px)]
    [&_.detail-panel:has([role=tablist])]:[--sticky-tabs:var(--pr-tabs-height)]">
    <title>activity · neenmachine</title>
    <PageHeader title="Activity" />
    <div ref={filterBar} className="relative mt-2 [@media(max-width:700px)]:mt-1 mb-2 flex shrink-0 flex-nowrap items-center gap-1.5 bg-toolbar px-3 py-1 max-[700px]:[&_:is(button,input)]:min-h-target-coarse max-[700px]:[&_button]:min-w-target-coarse max-[700px]:[&_input]:text-input-touch
      [&>.search-field]:ml-auto [&>.search-field]:min-w-0 [&_.choice-trigger-label]:sr-only [&_.choice-value]:flex-1 [&_.choice-value]:text-start
      [@media(max-width:700px)]:grid [@media(max-width:700px)]:grid-cols-[minmax(0,1fr)_minmax(0,1.25fr)_auto] [@media(max-width:700px)]:items-stretch
      [@media(max-width:700px)]:[&>.search-field]:order-first [@media(max-width:700px)]:[&>.search-field]:col-span-full [@media(max-width:700px)]:[&>.search-field]:ml-0" role="search" aria-label="activity">
      <Select label="source" value={source} options={sourceOptions} active={!!source} fit onValueChange={next => {
        const nextKind = !next && kind === operational ? keyActivity : kindUnder(next, kind)
        setFilter({ source: next, kind: nextKind === keyActivity ? null : nextKind })
      }} />
      <Select label="kind" value={kind} options={kindOptions} active={kind !== keyActivity} onValueChange={next => setFilter({ kind: next === keyActivity ? null : next })} />
      <div className="filter-actions inline-flex shrink-0 items-center justify-end gap-1.5 max-[700px]:min-w-[16px]">
        {hasFilterClear && <Button className="ghost h-auto min-w-control min-h-control px-[6px] py-0 font-normal wrap-anywhere" onClick={() => {
          // The button goes away: focus moves to the first filter, not the page.
          filterBar.current?.querySelector('button')?.focus()
          setFilter({ source: null, kind: null })
        }}>clear</Button>}
        {showUpdatingCue && timelineState.delayedQueryKey !== null && <span
          key={timelineState.delayedQueryKey}
          role="status"
          className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap font-mono text-2xs text-muted"
        >
          <span
            aria-hidden="true"
            className="box-border size-[12px] flex-none rounded-full border border-fg/25 border-t-fg forced-colors:border-transparent forced-colors:border-t-[CanvasText] forced-colors:border-r-[CanvasText] motion-safe:animate-spin motion-safe:[animation-duration:750ms] motion-reduce:border-r-fg"
          />
          <span className="max-[700px]:hidden" aria-hidden="true">updating…</span>
          <span className="sr-only">updating activity…</span>
        </span>}
      </div>
      <SearchField value={search} onChange={setSearch} label="search titles" placeholder="search titles" />
    </div>
    <SourceFailures sources={sources} retrying={sourcesRetrying} readFailed={sourcesReadFailed} onRetry={retrySources} />
    <Timeline state={timelineState.state} dispatch={timelineState.dispatch} page={timelineState.page} showInitialFooter={timelineState.showInitialFooter}
      onClear={source || kind !== keyActivity || q ? () => {
        // The button goes away with the empty state: focus moves to the first filter, not the page.
        filterBar.current?.querySelector('button')?.focus()
        setFilter({ source: null, kind: null, q: null })
      } : undefined} />
  </main>
}
