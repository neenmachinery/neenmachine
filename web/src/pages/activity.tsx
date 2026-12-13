import { useAgentContextRef } from '../AgentContextRef'
import { type KeyboardEvent as KeyEvent, type ReactNode, useEffect, useId, useMemo, useReducer, useRef, useState } from 'react'
import { type LoaderFunctionArgs, type ShouldRevalidateFunctionArgs, Link, useLoaderData } from 'react-router'
import { ListDetail, ListMore } from '../ListDetail'
import { highlightStyle, languageOf } from '../Code'
import { Markdown } from '../Markdown'
import type { DiffLine } from '../highlight'
import { textWorker, usePrefetchTextWorker, useTextWorker } from '../textWorker'
import type { MarkdownProps } from '../Markdown'
import { Ago, date, Time } from '../Time'
import { readJson } from '../api'
import { Button, buttonStyle, type ChoiceOption, CutStart, Glyph as FileGlyph, PageHeader, Popover, SearchField, Select, metaStyle, factsStyle } from '../ui'
import { kindOfName } from './artifactsApi'
import { isArcRef, isComment, priorities as ticketPriorities, statuses, type Comment, type Status, type Ticket } from './tasksApi'
import { statusName } from './tasksFilters'
import { TicketComment, TicketDescription, TicketIdentity } from './ticketContext'
import { setUrlParams, useUrlParams, useUrlSearch } from '../urlParams'

// The artifacts preview loads with the first uploaded file opened, not with this page. Not React.lazy: Suspense holds
// the first reveal for ~300 ms, and the file's own fetch would wait for it.
let preview: typeof import('../ArtifactPreview') | null | undefined
const loadPreview = () => import('../ArtifactPreview').then((module) => (preview = module))

const sourceNames = ['github', 'linear', 'neenmachine'] as const
type SourceName = typeof sourceNames[number]
type Source = {
  name: SourceName
  status: 'ok' | 'failed' | 'not_configured' | 'never'
  last_polled_at: string | null
  last_success_at: string | null
  error: string | null
}
type Sources = { sources: Source[]; kinds: Record<SourceName, string[]> }
type Activity = {
  id: number; source: SourceName; kind: string; title: string; url: string | null
  scope: string | null; actor: string | null; occurred_at: string
}
type EventPage = { events: Activity[]; next: string | null }

const keyActivity = 'key'
const operational = 'operational'
const operationalSource = 'neenmachine'
const operationalKinds = ['run_failed', 'service_down']

const kindLabels: ReadonlyMap<string, string> = new Map(Object.entries({
  pr_opened: 'PR opened', pr_closed: 'PR closed', pr_merged: 'PR merged', pr_reopened: 'PR reopened',
  review: 'PR review', issue_opened: 'issue opened', issue_created: 'issue created',
  issue_assigned: 'issue assigned', issue_state: 'issue state changed', issue_closed: 'issue closed',
  comment: 'comment', push: 'push', create: 'branch or tag created', release: 'release', deploy: 'deploy',
  run_failed: 'run failed', service_down: 'service down', service_up: 'service recovered', disk_low: 'low disk space',
  artifact_uploaded: 'artifact uploaded',
  ticket_created: 'ticket created', ticket_status_changed: 'ticket status changed',
  ticket_commented: 'ticket comment', project_deleted: 'project deleted',
}))

const label = (kind: string) => kindLabels.get(kind) ?? kind.replaceAll('_', ' ')

// Small status glyphs, colored the way GitHub and Linear color the same states.
type Shape = 'pr' | 'merge' | 'circle' | 'half' | 'done' | 'failed' | 'comment' | 'person' | 'commit' | 'tag' | 'up' | 'down' | 'file' | 'dot'
const glyphs: Record<string, [Shape, string]> = {
  pr_opened: ['pr', 'text-positive'], pr_reopened: ['pr', 'text-positive'], pr_merged: ['merge', 'text-purple'], pr_closed: ['pr', 'text-danger'],
  review: ['comment', 'text-muted'], comment: ['comment', 'text-muted'], issue_opened: ['circle', 'text-positive'], issue_created: ['circle', 'text-muted'],
  issue_assigned: ['person', 'text-muted'], issue_state: ['half', 'text-warning'], issue_closed: ['done', 'text-purple'],
  push: ['commit', 'text-muted'], create: ['commit', 'text-muted'], release: ['tag', 'text-muted'], deploy: ['up', 'text-positive'],
  run_failed: ['failed', 'text-danger'], service_down: ['down', 'text-danger'], service_up: ['up', 'text-positive'], disk_low: ['down', 'text-orange'],
  artifact_uploaded: ['file', 'text-muted'],
  ticket_created: ['circle', 'text-positive'], ticket_status_changed: ['half', 'text-warning'],
  ticket_commented: ['comment', 'text-muted'], project_deleted: ['failed', 'text-danger'],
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

function Glyph({ source, kind, title }: { source: SourceName; kind: string; title?: string }) {
  // An uploaded file shows its type, with the artifacts list's glyphs.
  if (kind === 'artifact_uploaded' && title) return <FileGlyph name={kindOfName(displayTitle({ kind, title }))} />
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
        Number.isInteger(event?.id) && sourceNames.includes(event.source) &&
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

async function loadSources(signal: AbortSignal) {
  const response = await fetch('/activity/api/sources', { signal, cache: 'no-store' })
  return readJson<Sources>(response, body =>
    Array.isArray(body?.sources) && body.sources.length === sourceNames.length &&
    sourceNames.every(name => {
      const source = body.sources.find((row: unknown) => (row as Source | null)?.name === name)
      return source && ['ok', 'failed', 'not_configured', 'never'].includes(source.status) &&
        (source.last_polled_at === null || timestamp(source.last_polled_at)) &&
        Array.isArray(body.kinds?.[name]) && body.kinds[name].every((kind: unknown) => typeof kind === 'string')
    }),
  )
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
  const kind = kindUnder(source, wanted === 'all' || wanted === operational || sourceNames.some(name => kinds[name].some(value => wanted === `${name}:${value}`)) ? wanted! : keyActivity)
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
  const keyKinds = [...new Set(sourceNames.flatMap(name => metadata.kinds[name].filter(kind =>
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

// A failed source is a button: its popover gives the reason, for touch and keyboard too.
function PollStatus({ source }: { source: Source }) {
  const { name, status, last_polled_at, last_success_at, error } = source
  const dot = <StatusDot source={source} />
  if (status === 'failed') return <Popover label={`${name} poll failed`} trigger={<Button className="max-[700px]:px-0" title={`${name} poll failed`}>
    <span className="inline-flex items-center gap-[6px] whitespace-nowrap">{dot}{name}<span className="inline-flex items-center gap-[6px] whitespace-nowrap">· <strong className="text-danger">failed</strong></span></span></Button>}>
    {() => <p>{error ?? 'unknown error'}. last success: {last_success_at ? date.format(new Date(last_success_at)) : 'never'}.</p>}
  </Popover>
  return <span className="inline-flex items-center gap-[6px] whitespace-nowrap [@media(max-width:700px)]:hidden" title={last_polled_at ? `polled ${date.format(new Date(last_polled_at))}` : undefined}>
    {dot}{name}<span className="inline-flex items-center gap-[6px] whitespace-nowrap [@media(min-width:701px)_and_(max-width:1100px)]:hidden">· {pollText(source)}</span>
  </span>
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
type Body = { body: Text; body_truncated: boolean }
type PrFile = { filename: Text; previous_filename?: Text; status: Text; additions: Count; deletions: Count; patch: Text; patch_truncated: boolean }
type TicketContext = {
  type: 'neenmachine_ticket'; url: string
  ticket: Pick<Ticket, 'key' | 'title' | 'status' | 'priority' | 'project' | 'arc' | 'body'> & { body_truncated: boolean }
  change: { type: 'status'; before: Status | null; after: Status }
    | { type: 'comment'; comment_id: string } | { type: 'other'; label: string }
  comments: (Comment & { body_truncated: boolean; event: boolean })[]
  comments_truncated: boolean
}

const ticketKinds = new Set(['ticket_created', 'ticket_status_changed', 'ticket_commented'])
const ticketHref = (url: unknown): url is string => typeof url === 'string' && /^\/tasks\?view=tickets&project=([A-Z][A-Z0-9]{1,9})&id=\1-[1-9][0-9]{0,18}$/.test(url)

function isTicketContext(value: any, event: Activity): value is TicketContext {
  const { ticket, change, comments } = value
  return ticketHref(value.url) && value.url === event?.url && event.source === 'neenmachine' && ticketKinds.has(event.kind) &&
    'string' === typeof ticket?.key && typeof ticket.title === 'string' && typeof ticket.body === 'string' &&
    typeof ticket.body_truncated === 'boolean' && statuses.includes(ticket.status) && ticketPriorities.includes(ticket.priority) &&
    typeof ticket.project?.id === 'string' && 'string' === typeof ticket.project.key && typeof ticket.project.name === 'string' &&
    (ticket.arc === null || isArcRef(ticket.arc)) &&
    (change?.type === 'status' ? (change.before === null || statuses.includes(change.before)) && statuses.includes(change.after)
      : change?.type === 'comment' ? typeof change.comment_id === 'string' : change?.type === 'other' && typeof change.label === 'string') &&
    typeof value.comments_truncated === 'boolean' && Array.isArray(comments) && comments.length <= 5 &&
    comments.every(comment => isComment(comment) && typeof comment.event === 'boolean' && typeof comment.body_truncated === 'boolean')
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
  conversation: { items: (Body & { id: string; author: Text; created_at: Text; state: Text; event: boolean })[]; truncated_before: boolean; truncated_after: boolean } | null
  problems: Partial<Record<'checks' | 'reviews' | 'review_count' | 'conversation' | 'event' | 'files', keyof typeof githubProblems>>
}

function isGitHubParent(value: any, event: Activity | null): value is GitHubParent {
  const { context, checks, reviews, conversation, problems } = value
  const text = (v: unknown) => v === null || typeof v === 'string'
  const body = (v: any) => v && text(v.body) && typeof v.body_truncated === 'boolean'
  const count = (v: unknown) => typeof v === 'number' && Number.isSafeInteger(v) && v >= 0
  const summary = (v: any, keys: string[]) => v && keys.every(key => count(v[key])) && typeof v.truncated === 'boolean'
  return event?.source === 'github' && context && (context.type === 'issue' || context.type === 'pr') &&
    count(context.number) && typeof context.title === 'string' && typeof context.url === 'string' &&
    context.url === event.url?.split('#')[0] && ['open', 'closed', 'merged'].includes(value.state) && text(value.author) && body(value) &&
    (checks === null || summary(checks, ['total', 'passed', 'failed', 'pending', 'other'])) &&
    (reviews === null || (summary(reviews, ['approved', 'changes_requested', 'commented', 'dismissed']) && (reviews.total === null || count(reviews.total)))) &&
    (conversation === null || (Array.isArray(conversation?.items) && conversation.items.length <= 5 &&
      typeof conversation.truncated_before === 'boolean' && typeof conversation.truncated_after === 'boolean' &&
      conversation.items.every((item: any) => body(item) && typeof item.id === 'string' && text(item.author) && text(item.state) &&
        (item.created_at === null || timestamp(item.created_at)) && typeof item.event === 'boolean'))) &&
    problems && typeof problems === 'object' && Object.values(problems).every(reason => typeof reason === 'string' && Object.hasOwn(githubProblems, reason)) &&
    (value.type !== 'github_pr' || ((value.files === null || (Array.isArray(value.files) && value.files.length <= 20)) &&
      typeof value.files_truncated === 'boolean' && Array.isArray(value.labels)))
}

type Detail =
  | TicketContext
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
    labels: string[]; project: Text; cycle: Text; cycle_number: Count; description: Text; description_truncated: boolean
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
      if (['github_parent', 'github_pr'].includes(body.detail?.type) && !isGitHubParent(body.detail, body.event)) throw new Error('unexpected GitHub context')
      if (controller.signal.aborted) return
      if (response.ok) details.set(id, body)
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
  const retry = <button type="button" className="min-h-target-coarse -mx-[.35rem] -my-3 border-0 bg-transparent px-[.35rem] py-3 text-muted [font:inherit] underline decoration-line-strong underline-offset-[.2em] cursor-pointer touch-manipulation hover:enabled:text-fg hover:enabled:decoration-current active:enabled:text-fg disabled:no-underline disabled:cursor-progress" aria-disabled={retrying || undefined} onClick={() => {
    if (retrying) return
    if (ticketEvent) setRetrying(true)
    else setReply('loading')
    setAttempt(attempt + 1)
  }}>retry</button>
  const kindLine = event && <p className="mx-0 mt-0 mb-[8px] flex items-center gap-[8px] font-mono text-[12px]/[18px] font-medium text-muted min-[701px]:min-h-[28px] min-[701px]:mt-[-34px] min-[701px]:pr-[36px]"><Glyph source={event.source} kind={event.kind} />{label(event.kind)}</p>
  const fileId = artifact && typeof reply === 'object' && !reply.error && reply.status !== 404 && reply.detail?.type === 'neenmachine' && reply.detail.artifact_id
  // The shared summary supplies the destination once it knows the file's current folder.
  const openArtifact = artifact && typeof event.url === 'string' && /^\/artifacts\/[0-9a-f]{32}$/.test(event.url)
    ? <p><Link data-primitive="" data-ui="button" className={`${buttonStyle} button min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`} to={event.url}>open in artifacts</Link></p> : null
  return <article className="event-detail [&_.button:not([role=tab])]:mt-2
    [&_.artifact-actions_.button:not(.primary)]:border-transparent [&_.artifact-actions_.button:not(.primary)]:hover:border-transparent [&_.artifact-actions_.button:not(.primary)]:active:border-transparent" aria-busy={reply === 'loading' || retrying}>
    {kindLine}
    {parent || artifact ? <p>{title}</p> : <h2>{title ?? 'activity event'}</h2>}
    {gitDetail && event?.title !== title && event?.title !== gitDetail.context.title && <p className="mt-1 mb-0 text-muted">{event?.title}</p>}
    {!event && reply !== 'loading' && <p className="text-muted">this event is not in the loaded list.</p>}
    {event && <p className={`${metaStyle} mt-1.5 mb-0 mx-0 font-mono text-[12px]/[18px]`}>
      <span>{event.source}</span>
      {event.actor && <span>{event.actor}</span>}
      {event.scope && <span>{event.scope}</span>}
      <Time iso={event.occurred_at} />
    </p>}
    {!parent && openTicket}
    {!fileId && openArtifact}
    {gitDetail && <p className={`${metaStyle} mt-1 mb-0 mx-0 font-mono text-[12px]/[18px]`}><span>current {gitName}</span><span>{gitDetail.state}</span><span>{gitDetail.author ?? 'unknown author'}</span></p>}
    {!ticketEvent && event && href && <p className="mt-3 mb-0"><a className={`inline-flex min-h-target-pointer items-center font-mono text-[13px]/[20px] text-fg underline decoration-line-strong underline-offset-[.2em] hover:decoration-current${gitObject ? ' pointer-coarse:min-h-target-coarse' : ''}`} href={gitObject ? href.split('#')[0] : href} target="_blank" rel="noreferrer noopener">
      {gitObject ? `open ${gitName} on GitHub` : event.source === 'neenmachine' ? 'open' : `open on ${event.source}`}<span aria-hidden="true"> ↗</span>
    </a></p>}
    {reply === 'loading' ? <p className="text-muted" role="status">{ticketEvent ? 'loading ticket context…' : 'loading details…'}</p>
      : ticketEvent && (reply === 'failed' || reply.error) ?
        (typeof reply === 'object' && reply.status === 404 && reply.event
          ? <div><h3 className="mx-0 mt-7 mb-2 text-[1rem]">ticket unavailable</h3><p className="text-muted">it may be deleted, in trash, or no longer visible.</p></div>
          : typeof reply === 'object' && reply.status === 404
            ? <p className="text-muted">activity event not found.</p>
            : <p role="alert">could not load the ticket context. {retry}</p>)
      : reply === 'failed' ? <p role="alert">details are unavailable. {retry}</p>
      // A missing event (404) has no event to retry; provider errors (403, 502, 503) can pass on a later try.
      // 403: the repo is outside NM_GITHUB_REPOS. Not a failure; the original page is one click away.
      : reply.status === 404 && artifact ? <p className="text-muted">activity event not found.</p>
      : reply.status === 404 && gitObject ? <div><h3 className="mx-0 mt-7 mb-2 text-[1rem]">{gitName} unavailable</h3><p className="text-muted">it may have been deleted or is no longer visible.</p></div>
      : reply.status === 403 && reply.error === 'GitHub denied access to this object' ? <p className="text-muted">GitHub denied access to this {gitName}.</p>
      : reply.status === 403 ? <p className="text-muted">details are not enabled for {event?.scope ?? 'this repository'}.</p>
      : reply.error ? <p role="alert">details are unavailable: {reply.error.toLowerCase()}.{reply.event && <> {retry}</>}</p>
      : fileId ? <Uploaded id={fileId} fallbackLink={openArtifact} />
      : artifact ? <p className="text-muted">no artifact preview is available for this event.</p>
      : parent ? <TicketParent detail={parent} link={openTicket} />
      : reply.detail ? <DetailView detail={reply.detail} markdown={{
        repo: event?.source === 'github' ? event.scope ?? undefined : undefined, event: id, itemUrl: href ?? undefined,
      }} />
      : <p className="text-muted">no details for this event.</p>}
  </article>
}

function TicketParent({ detail: { ticket, change, comments, comments_truncated }, link }: { detail: TicketContext; link: ReactNode }) {
  return <div className="mt-6 wrap-anywhere">
    <TicketIdentity ticket={ticket} project={<span>{ticket.project.name}</span>} />
    <h2>{ticket.title}</h2>
    <p className={`${metaStyle} mt-[.35rem] mb-0 mx-0 text-[12px]`}><span>current ticket</span><span className="inline-block px-[6px] text-muted text-[11px]/[18px] font-medium no-underline whitespace-nowrap">{statusName(ticket.status)}</span>
      {ticket.arc && <span className="inline-block px-[6px] text-muted text-[11px]/[18px] font-medium no-underline whitespace-nowrap">{ticket.arc.title}</span>}
    </p>
    {link}
    {change.type !== 'comment' && <section className="mt-6 bg-selected px-4 py-3 [&>:last-child]:mb-0">
      <h3 className="mx-0 mt-0 mb-1.5 font-mono text-[12px]/[18px] text-muted">event change</h3>
      <p>{change.type === 'other' ? change.label : change.before
        ? <>{statusName(change.before)} <span aria-label="to">→</span> {statusName(change.after)}</>
        : <>status changed to {statusName(change.after)}</>}</p>
    </section>}
    <section className="mt-6">
      <h3 className="mx-0 mt-7 mb-2 text-[1rem]">description</h3>
      <ContextDescription truncated={ticket.body_truncated} shortened="description is shortened. open ticket for the full description.">
        <TicketDescription body={ticket.body} />
      </ContextDescription>
    </section>
    <section className="mt-6">
      <h3 className="mx-0 mt-7 mb-2 text-[1rem]">recent comments</h3>
      {comments.length === 0 && <p className="text-muted">no comments yet.</p>}
      {comments.map(comment => <TicketComment key={comment.id} comment={comment} className={comment.event ? 'bg-selected px-4 py-3 [&>:last-child]:mb-0' : undefined}
        label={comment.event ? 'event comment' : undefined}>
        {comment.body_truncated && <p className="text-muted">comment is shortened. open ticket to read it in full.</p>}
      </TicketComment>)}
      {comments_truncated && <p className="text-muted">showing {comments.length} comments. open ticket for the full conversation.</p>}
    </section>
  </div>
}

function ContextDescription({ children, truncated, shortened }: { children: ReactNode; truncated: boolean; shortened: string }) {
  const description = useRef<HTMLDivElement>(null)
  const descriptionId = useId()
  const [expanded, setExpanded] = useState(false)
  const [overflows, setOverflows] = useState(false)
  useEffect(() => {
    if (expanded || truncated) return
    const box = description.current!
    const measure = () => setOverflows(box.scrollHeight > box.clientHeight)
    const observer = new ResizeObserver(measure)
    observer.observe(box)
    if (box.firstElementChild) observer.observe(box.firstElementChild)
    measure()
    return () => observer.disconnect()
  }, [expanded, truncated])

  return <>
      <div id={descriptionId} ref={description} className="data-[collapsed=true]:max-h-72 data-[collapsed=true]:overflow-auto" data-collapsed={!expanded && !truncated}
        tabIndex={!expanded && overflows ? 0 : undefined} aria-label={!expanded && overflows ? 'description preview' : undefined}>
        <div>{children}</div>
      </div>
      {truncated ? <p className="text-muted">{shortened}</p>
        : (overflows || expanded) && <button type="button" className="min-h-target-coarse -mx-[.35rem] -my-3 border-0 bg-transparent px-[.35rem] py-3 text-muted [font:inherit] underline decoration-line-strong underline-offset-[.2em] cursor-pointer touch-manipulation hover:enabled:text-fg hover:enabled:decoration-current active:enabled:text-fg disabled:no-underline disabled:cursor-progress pointer-coarse:min-h-target-coarse" aria-expanded={expanded} aria-controls={descriptionId}
          onClick={(event) => {
            const button = event.currentTarget
            setExpanded(!expanded)
            if (expanded) requestAnimationFrame(() => button.scrollIntoView({ block: 'nearest' }))
          }}>{expanded ? 'show less' : 'show more'}</button>}
  </>
}

function Facts({ rows }: { rows: [string, ReactNode][] }) {
  const shown = rows.filter(([, value]) => value !== null && value !== undefined && value !== false && value !== '')
  return shown.length > 0 && <dl className={factsStyle}>{shown.map(([name, value]) => <div key={name}><dt>{name}</dt><dd>{value}</dd></div>)}</dl>
}

// Provider dates are text; show them in local time when they parse.
function when(text: Text) {
  return text && (timestamp(text) ? <Time iso={text} /> : text)
}

type Context = Omit<MarkdownProps, 'text'>

function BodyText({ text, truncated, empty, markdown }: { text: Text; truncated: boolean; empty: string; markdown: Context }) {
  return <>
    {text ? <Markdown text={text} {...markdown} /> : <p className="text-muted">{empty}</p>}
    {truncated && <p className="text-muted">the text is cut here; the rest is on the original page.</p>}
  </>
}

// The worker splits the patch and highlights each line (see diffLines); until it answers, or when it
// cannot, the patch shows as plain text.
function Diff({ filename, patch, language }: { filename: Text; patch: string; language?: string }) {
  const lines = useTextWorker<DiffLine[]>((done) => textWorker.diff(patch, language, done), patch, language)
  const box = useRef<HTMLPreElement>(null)
  const [scrollable, setScrollable] = useState(false)
  useEffect(() => {
    const pre = box.current!
    const readable = patch.trim() !== ''
    const measure = () => setScrollable(readable && pre.scrollWidth > pre.clientWidth)
    // The panel can resize, and the worker can change the width of its contents.
    const observer = new ResizeObserver(measure)
    observer.observe(pre)
    observer.observe(pre.firstElementChild!)
    measure()
    return () => observer.disconnect()
  }, [patch])
  return <pre ref={box} className="diff mt-[.4rem] mb-0 mx-0 py-[.6rem] px-0 overflow-x-auto bg-hover rounded-control font-mono text-[12px]/[18px] whitespace-pre [tab-size:4] [&>code]:inline-block [&>code]:min-w-full [&>code]:text-[1em] [&>code>span]:block [&>code>span]:px-[.8rem]" tabIndex={scrollable ? 0 : -1}
    role={scrollable ? 'region' : undefined} aria-label={scrollable ? `${filename ?? 'unnamed file'} diff` : undefined}
    onKeyDown={event => {
      if (!scrollable || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return
      if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return
      // WebKit doesn't reliably scroll a focused pre with horizontal arrow keys.
      event.preventDefault()
      event.currentTarget.scrollLeft += event.key === 'ArrowLeft' ? -40 : 40
    }}>
    <code>{lines ? lines.map(({ kind, text, html }, n) => <span key={n} className={`${kind}${kind === 'add' ? ' bg-[color-mix(in_srgb,var(--color-added)_14%,transparent)]' : kind === 'del' ? ' bg-[color-mix(in_srgb,var(--color-deleted)_14%,transparent)]' : kind === 'hunk' ? ' text-muted' : ''}`}>
      {html ? <>{text[0]}<span className={highlightStyle} dangerouslySetInnerHTML={{ __html: html }} /></> : text || ' '}
    </span>) : <span>{patch}</span>}</code>
  </pre>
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
    <div role="tablist" className="sticky top-(--sticky-bar) z-1 mt-2 mb-0 -mx-[28px] box-border flex h-(--pr-tabs-height) gap-[4px] border-b border-line-soft bg-canvas px-[28px] py-[6px] [@media(max-width:700px)]:-mx-[16px] [@media(max-width:700px)]:px-[16px]" aria-label="pull request" onKeyDown={onKeyDown}>
      {prTabs.map(name => <Button key={name} ref={button => { buttons.current[name] = button }}  role="tab"
        id={`${id}-${name}`} className="ghost" compact aria-selected={name === tab} aria-controls={name === tab ? `${id}-panel` : undefined}
        tabIndex={name === tab ? 0 : -1} onClick={() => name !== tab && show(name, false)}>
        {name === 'files' ? <>files <span className="text-muted">{detail.files_truncated ? `${files}+` : detail.files === null ? null : files}</span></> : name}
      </Button>)}
    </div>
    <div role="tabpanel" tabIndex={0} id={`${id}-panel`} aria-labelledby={`${id}-${tab}`}>
      {tab === 'description' ? <>
        <Facts rows={[
          ['branch', detail.head && detail.base && <code>{detail.head} → {detail.base}</code>],
          ['opened', when(detail.created_at)], ['merged', when(detail.merged_at)],
          ['closed', !detail.merged_at && when(detail.closed_at)], ['labels', detail.labels.join(', ')],
        ]} />
        <GitHubContext detail={detail} markdown={markdown} />
      </> : detail.files === null ? <p className="text-muted">files are unavailable. {problem(detail, 'files')}</p> : <>
        {files === 0 && <p className="text-muted">no changed files.</p>}
        {files > 3 && <ul className="mt-4 mx-0 mb-0 list-none rounded-control border border-line-soft p-0 text-[12px]" aria-label="changed files">{detail.files.map((file, n) => <li key={n} className="not-first:border-t not-first:border-line-soft">
          <a className="flex min-h-[28px] items-center gap-[12px] px-[10px] no-underline focus-visible:outline-offset-[-2px] hover:bg-hover active:bg-selected active:text-fg active:duration-0 pointer-coarse:min-h-(--spacing-target-coarse)" href={`#${id}-file-${n}`} onClick={event => {
            event.preventDefault()
            const section = document.getElementById(`${id}-file-${n}`)
            section?.scrollIntoView({ block: 'start' })
            section?.focus({ preventScroll: true })
          }}><CutStart className="min-w-0 flex-1 @container overflow-hidden text-clip whitespace-nowrap text-left font-mono text-[12px]/[18px]
            [&>bdi]:[--cut:min(100%_-_100cqw,(100%_-_100cqw)_*_1000)] [&>bdi]:relative [&>bdi]:inline-block
            [&>bdi>span]:inline-block [&>bdi>span]:[mask-image:linear-gradient(to_right,transparent_calc(var(--cut)_+_1em),#000_calc(var(--cut)_+_1.75em))]
            [&>bdi]:before:content-['…'/''] [&>bdi]:before:pointer-events-none [&>bdi]:before:absolute [&>bdi]:before:left-(--cut)">{file.filename ?? 'unnamed file'}</CutStart><Counts file={file} /></a>
        </li>)}</ul>}
        {detail.files.map((file, n) => <section key={n} id={`${id}-file-${n}`} tabIndex={-1} className="diff-file mt-[1.25rem] focus:outline-none">
          <p className={`${metaStyle} mt-[.35rem] mb-0 mx-0 text-[12px]`}>
            <code className="filename text-fg wrap-anywhere">{file.previous_filename && <>{file.previous_filename} → </>}{file.filename ?? 'unnamed file'}</code>
            {file.status && <span>{file.status}</span>}
            <Counts file={file} />
          </p>
          {file.patch ? <Diff filename={file.filename} patch={file.patch} language={languageOf(file.filename)} /> : <p className="text-muted">{noPatch(file)}</p>}
          {file.patch_truncated && <p className="text-muted">diff cut at 300 lines.</p>}
        </section>)}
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
  return module ? <module.ArtifactSummary id={id} head={fallbackLink} /> : <>{fallbackLink}<p className="text-muted" role="status">loading preview…</p></>
}

function problem(detail: GitHubParent, section: keyof GitHubParent['problems']) {
  const reason = detail.problems[section]
  return reason && githubProblems[reason]
}

function GitHubContext({ detail, markdown }: { detail: GitHubParent; markdown: Context }) {
  const { context, checks, reviews, conversation } = detail
  const reviewEvent = markdown.itemUrl?.includes('#pullrequestreview-')
  const around = markdown.itemUrl?.includes('#')
  const parentMarkdown = { ...markdown, itemUrl: context.url }
  return <div className="mt-6 wrap-anywhere">
    <section className="mt-6">
      <h3 className="mx-0 mt-7 mb-2 text-[1rem]">description</h3>
      <ContextDescription truncated={detail.body_truncated} shortened="description is shortened. open on GitHub to read the rest.">
        <BodyText text={detail.body} truncated={false} empty="no description." markdown={parentMarkdown} />
      </ContextDescription>
    </section>
    {context.type === 'pr' && <section className="mt-6">
      <h3 className="mx-0 mt-7 mb-2 text-[1rem]">checks and reviews</h3>
      <Facts rows={[
        ['checks', checks ? checks.total === 0 ? 'no check runs.' : <>
          {checks.passed} passed · {checks.pending} pending · {checks.failed} failed{checks.other > 0 && ` · ${checks.other} neutral or skipped`}
          {checks.truncated && <> · showing {checks.passed + checks.pending + checks.failed + checks.other} of {checks.total}</>}
        </> : <>checks unavailable. {problem(detail, 'checks')}</>],
        ['reviews', reviews ? reviews.total === 0 ? 'no reviews yet.' : <>
          {reviews.approved} approved · {reviews.changes_requested} changes requested · {reviews.commented} commented
          {reviews.dismissed > 0 && ` · ${reviews.dismissed} dismissed`}
          {reviews.truncated && <> · based on at most the first 20 reviews{reviews.total !== null && ` of ${reviews.total}`}. {problem(detail, 'review_count')}</>}
        </> : <>reviews unavailable. {problem(detail, 'reviews')}</>],
      ]} />
    </section>}
    <section className="mt-6">
      <h3 className="mx-0 mt-7 mb-2 text-[1rem]">{reviewEvent ? 'conversation around this review' : around ? 'conversation around this comment' : 'recent comments'}</h3>
      {problem(detail, 'event') && <p className="text-muted">the event {reviewEvent ? 'review' : 'comment'} is unavailable. {problem(detail, 'event')}</p>}
      {(conversation === null || problem(detail, 'conversation')) && <p className="text-muted">{conversation ? 'nearby conversation' : 'conversation'} unavailable. {problem(detail, 'conversation')}</p>}
      {conversation?.items.length === 0 && <p className="text-muted">{reviewEvent ? 'no reviews to show.' : 'no comments yet.'}</p>}
      {conversation?.items.map(item => <article key={item.id} className={item.event ? 'mt-4 border border-line-strong bg-selected p-3 [&>:last-child]:mb-0' : 'mt-4 border-t border-line-soft pt-3'}>
        <p className={`${metaStyle} mt-[.35rem] mb-0 mx-0 text-[12px]`}>
          {item.event && <strong>{reviewEvent ? 'event review' : 'event comment'}</strong>}
          <span>{item.author ?? 'unknown author'}</span>{item.created_at && <Time iso={item.created_at} />}
          {item.state && <span className={`inline-block rounded-control border border-current px-2 py-[.1rem] text-[12px] font-medium ${item.state === 'approved' ? 'text-positive' : item.state === 'changes_requested' ? 'text-danger' : item.state === 'commented' || item.state === 'dismissed' ? 'text-muted' : ''}`}>{item.state.replaceAll('_', ' ')}</span>}
        </p>
        <ContextDescription truncated={item.body_truncated} shortened="this message is shortened. open on GitHub to read the rest.">
          <BodyText text={item.body} truncated={false} empty="no text." markdown={item.event ? markdown : parentMarkdown} />
        </ContextDescription>
      </article>)}
      {conversation && (conversation.truncated_before || conversation.truncated_after) && <p className="text-muted">this is a partial conversation. open on GitHub for the full thread.</p>}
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
    case 'github_create': return <Facts rows={[['ref', detail.ref && <code>{detail.ref}</code>]]} />
    case 'github_release': return <>
      <Facts rows={[['tag', detail.tag && <code>{detail.tag}</code>], ['name', detail.name]]} />
      <BodyText text={detail.body} truncated={detail.body_truncated} empty="no release notes." markdown={markdown} />
    </>
    case 'linear_issue': return <>
      <Facts rows={[
        ['issue', detail.identifier], ['title', detail.title], ['state', detail.state], ['assignee', detail.assignee ?? 'unassigned'],
        ['priority', detail.priority !== null && (priorities[detail.priority] ?? detail.priority)], ['labels', detail.labels.join(', ')],
        ['project', detail.project], ['cycle', detail.cycle ?? (detail.cycle_number !== null && `cycle ${detail.cycle_number}`)],
      ]} />
      <BodyText text={detail.description} truncated={detail.description_truncated} empty="no description." markdown={markdown} />
      {detail.comments.length > 0 && <h3 className="mx-0 mt-7 mb-2 text-[1rem]">latest comments</h3>}
      {detail.comments.map((comment, n) => <section key={n} className="mt-4 border-t border-line-soft pt-3">
        <p className={`${metaStyle} mt-[.35rem] mb-0 mx-0 text-[12px]`}><span>{comment.author ?? 'someone'}</span>{when(comment.created_at)}</p>
        <BodyText text={comment.body} truncated={comment.body_truncated} empty="no text." markdown={markdown} />
      </section>)}
    </>
    case 'neenmachine': return <Facts rows={[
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

// `tick` changes once a minute while the page is visible: the newest rows are fetched again and put
// in front of the loaded ones, so selection and scroll stay.
function Timeline({ query, initial, tick, onClear }: { query: string; initial?: EventPage; tick: number; onClear?: () => void }) {
  const [state, dispatch] = useReducer(timeline, null, () => ({ query, shown: initial && { query, page: initial }, pending: initial ? null : {}, failed: false }))
  const refreshed = useRef(tick)
  if (state.query !== query) {
    // The new query's first page is fetched now: the next refresh waits for the next tick.
    refreshed.current = tick
    dispatch({ type: 'query', query })
  }
  const { pending, failed, shown } = state
  const page = shown?.query === state.query ? shown.page : undefined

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
  }, [selected, page, pending, failed])
  const footer = <>
    {!page && pending && !failed && <p className="list-note m-0 px-gutter py-3 text-muted" role="status">loading activity…</p>}
    <ListMore label="show older" loading={page ? 'loading older activity…' : 'loading activity…'} onLoad={loadMore} more={moreState(page, !!pending, failed)} />
  </>
  return <>
    {page && page.events.length === 0 ? <p className="list-note m-0 px-gutter py-3 text-muted" role="status">
      {onClear ? <>no activity matches.{' '}<button type="button" className="min-h-target-coarse -mx-[.35rem] -my-3 border-0 bg-transparent px-[.35rem] py-3 text-muted [font:inherit] underline decoration-line-strong underline-offset-[.2em] cursor-pointer touch-manipulation hover:enabled:text-fg hover:enabled:decoration-current active:enabled:text-fg disabled:no-underline disabled:cursor-progress" onClick={onClear}>clear filters</button></>
        : query ? 'no activity matches. try a different search or filter.' : 'no activity yet. events appear here after a source polls.'}
    </p> : <ListDetail
      // A new query's rows start at the top; the last query's rows stay, dimmed, until they arrive. The list is there
      // while the first page loads or fails too, so its footer (and focus on its retry) stays when the rows arrive.
      key={shown?.query ?? state.query} busy={!!shown && shown.query !== state.query}
      items={items}
      group={event => dayLabel(event.occurred_at)}
      renderGroupHeader={(name, rows) => <h2 className="group-label sticky top-0 z-[2] m-0 flex h-(--group-label-height) items-center gap-2 bg-toolbar px-4 font-mono text-[14px]/[20px] font-semibold">{name} <span className="font-normal text-[12px] text-muted tabular-nums">{rows.length}</span></h2>}
      // The glyph is decoration; screen readers hear the kind word instead.
      title={event => <><Glyph source={event.source} kind={event.kind} title={event.title} /><span className="sr-only">{label(event.kind)}: </span><span className="row-title min-w-0 wrap-anywhere font-sans text-[16px]/[1.35]">
        {displayTitle(event)}
      </span></>}
      meta={event => <>
        <span className="cell truncate text-end font-mono text-[12px]/[18px] text-muted w-auto max-w-52 pr-[16px] [@media(max-width:700px)]:hidden [@container(max-width:560px)]:hidden">{event.scope ?? event.source}</span>
        <time className="cell truncate text-end text-[12px] text-muted time [@container(max-width:300px)]:hidden w-[4.75rem]" dateTime={event.occurred_at}>{clock.format(new Date(event.occurred_at))}</time>
      </>}
      href={event => itemHref(event.url)}
      panel={(id, event) => <EventPanel key={id} id={id} item={event && { ...event, id: Number(id) }} />}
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
  useEffect(() => {
    if (!tick) return
    const controller = new AbortController()
    void loadSources(controller.signal).then(body => setSources(body.sources), () => {})
    return () => controller.abort()
  }, [tick])

  const filterBar = useRef<HTMLDivElement>(null)

  // The source menu carries each source's poll status, so it stays reachable on a phone.
  const sourceOptions: ChoiceOption[] = [{ value: '', label: 'all sources' }, ...sources.map(row =>
    ({ value: row.name, label: row.name, icon: <StatusDot source={row} />, hint: pollText(row) }))]
  // One source shows only its kinds; all sources group them, so "comment" says whose it is.
  const kindOptions: ChoiceOption[] = [{ value: keyActivity, label: 'key activity' }, { value: 'all', label: 'all kinds' },
    ...(!source || source === operationalSource ? [{ value: operational, label: 'operational issues', hint: operationalKinds.map(label).join(' · ') }] : []),
    // A source that is not configured shows only the kind a URL already picked, so the chip names it.
    ...sources.filter(({ name }) => !source || name === source).flatMap(({ name, status }) =>
      kinds[name].filter(value => status !== 'not_configured' || kind === `${name}:${value}`).map(value => ({ value: `${name}:${value}`, label: label(value), group: source ? undefined : name, icon: <Glyph source={name} kind={value} /> })))]

  return <main className="activity mx-auto box-border flex h-full w-full max-w-[1040px] flex-col px-[48px] pt-[76px] max-[900px]:px-5 max-[700px]:pt-[30px] [&>.list-detail]:min-h-0 [&>.list-detail]:flex-1
    [&>.list-detail>.list-column]:h-full [&>.list-detail>.list-column]:overflow-auto
    [&_.list-column]:[--group-label-height:44px] [&_.rows>.row]:min-h-[47px] [&_.rows>.row]:grid-cols-[minmax(0,1fr)] [&_.rows>.row:nth-child(odd):not([data-current],[data-picked])]:bg-stripe [@media(hover:hover)_and_(pointer:fine)]:[&_.rows>.row:not([data-current],[data-picked]):hover]:bg-hover [&_.rows>.row>[data-id]]:min-h-[47px] [&_.rows>.row>[data-id]]:min-w-0 [&_.rows>.row>[data-id]]:py-2
    [&_.detail-panel:has([role=tablist])]:[--sticky-tabs:var(--pr-tabs-height)]">
    <title>activity · neenmachine</title>
    <PageHeader title="Activity" description="Events from connected sources." action={
      <div className="flex max-w-[24rem] flex-wrap justify-end gap-x-4 gap-y-1 font-mono text-[12px]/[18px] text-muted max-[700px]:max-w-[8.5rem] max-[700px]:[&_button]:min-h-target-coarse" role="group" aria-label="source status">
        {sources.map(source => <PollStatus key={source.name} source={source} />)}
      </div>
    } />
    <div ref={filterBar} className="relative mt-[43px] max-[700px]:mt-[25px] mb-2 flex shrink-0 flex-nowrap items-center gap-1.5 bg-toolbar px-3 py-1 max-[700px]:[&_:is(button,input)]:min-h-target-coarse max-[700px]:[&_button]:min-w-target-coarse max-[700px]:[&_input]:text-[16px]
      [&>.search-field]:ml-auto [&>.search-field]:min-w-0 [&_.choice-trigger-label]:sr-only [&_.choice-value]:flex-1 [&_.choice-value]:text-start
      [@media(max-width:700px)]:grid [@media(max-width:700px)]:grid-cols-[minmax(0,1fr)_minmax(0,1.25fr)] [@media(max-width:700px)]:items-stretch
      [@media(max-width:700px)]:has-[>.button]:grid-cols-[minmax(0,1fr)_minmax(0,1.25fr)_fit-content(25%)]
      [@media(max-width:700px)]:[&>.search-field]:order-first [@media(max-width:700px)]:[&>.search-field]:col-span-full [@media(max-width:700px)]:[&>.search-field]:ml-0" role="search" aria-label="activity">
      <Select label="source" value={source} options={sourceOptions} active={!!source} fit onValueChange={next => {
        const nextKind = !next && kind === operational ? keyActivity : kindUnder(next, kind)
        setFilter({ source: next, kind: nextKind === keyActivity ? null : nextKind })
      }} />
      <Select label="kind" value={kind} options={kindOptions} active={kind !== keyActivity} onValueChange={next => setFilter({ kind: next === keyActivity ? null : next })} />
      {(source || kind !== keyActivity) && <Button className="ghost h-auto min-w-control min-h-control px-[6px] py-0 font-normal wrap-anywhere" compact onClick={e => {
        // The button goes away: focus moves to the first filter, not the page.
        e.currentTarget.parentElement?.querySelector('button')?.focus()
        setFilter({ source: null, kind: null })
      }}>clear</Button>}
      <SearchField value={search} onChange={setSearch} label="search titles" placeholder="search titles" />
    </div>
    <Timeline query={filter} tick={tick} initial={filter === initialQuery ? initial : undefined}
      onClear={source || kind !== keyActivity || q ? () => {
        // The button goes away with the empty state: focus moves to the first filter, not the page.
        filterBar.current?.querySelector('button')?.focus()
        setFilter({ source: null, kind: null, q: null })
      } : undefined} />
  </main>
}
