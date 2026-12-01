import { useEffect, useState } from 'react'
import { type LoaderFunctionArgs, useLoaderData } from 'react-router'
import { Ago, date } from '../Time'
import { readJson } from '../api'

const sourceNames = ['github', 'linear', 'neenmachine'] as const
type SourceName = typeof sourceNames[number]
type Source = {
  name: SourceName
  status: 'ok' | 'failed' | 'not_configured' | 'never'
  last_polled_at: string | null
}
type Sources = { sources: Source[]; kinds: Record<SourceName, string[]> }
type Activity = { id: number; source: SourceName; title: string; url: string | null; occurred_at: string }
type EventPage = { events: Activity[]; next: string | null }

const kindLabels: ReadonlyMap<string, string> = new Map(Object.entries({
  pr_opened: 'PR opened', pr_closed: 'PR closed', pr_merged: 'PR merged', pr_reopened: 'PR reopened',
  review: 'PR review', issue_opened: 'issue opened', issue_created: 'issue created',
  issue_assigned: 'issue assigned', issue_state: 'issue state changed', issue_closed: 'issue closed',
  comment: 'comment', push: 'push', create: 'branch or tag created', release: 'release', deploy: 'deploy',
  run_failed: 'run failed', service_down: 'service down', service_up: 'service recovered', disk_low: 'low disk space',
}))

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

export async function loader({ request: { signal } }: LoaderFunctionArgs) {
  const [metadata, initial] = await Promise.all([
    fetch('/activity/api/sources', { signal, cache: 'no-store' }).then(response =>
      readJson<Sources>(response, body =>
        Array.isArray(body?.sources) && body.sources.length === sourceNames.length &&
        sourceNames.every(name => {
          const source = body.sources.find((row: unknown) => (row as Source | null)?.name === name)
          return source && ['ok', 'failed', 'not_configured', 'never'].includes(source.status) &&
            (source.last_polled_at === null || timestamp(source.last_polled_at)) &&
            Array.isArray(body.kinds?.[name]) && body.kinds[name].every((kind: unknown) => typeof kind === 'string')
        }),
      ),
    ),
    loadEvents('', signal),
  ])
  return { ...metadata, initial }
}

function PollStatus({ source: { name, status, last_polled_at } }: { source: Source }) {
  return <span>{name} · {status === 'failed' ? <strong className="failed">failed</strong>
    : status === 'not_configured' ? 'not configured'
    : last_polled_at ? <>polled <Ago iso={last_polled_at} /></> : 'not polled yet'}</span>
}

const dayFormat = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', year: 'numeric' })
const clock = new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit' })

function dayGroups(events: Activity[]) {
  const yesterday = new Date()
  const today = dayFormat.format(yesterday)
  yesterday.setDate(yesterday.getDate() - 1)
  const previous = dayFormat.format(yesterday)
  const groups = new Map<string, Activity[]>()
  for (const event of events) {
    const day = dayFormat.format(new Date(event.occurred_at))
    const label = day === today ? 'today' : day === previous ? 'yesterday' : day
    const group = groups.get(label)
    if (group) group.push(event)
    else groups.set(label, [event])
  }
  return groups
}

function itemHref(url: string | null) {
  if (!url) return null
  try {
    const parsed = new URL(url, window.location.origin)
    if (parsed.protocol === 'https:' || parsed.protocol === 'http:') return parsed.href
  } catch { /* Missing or invalid item links leave the title as text. */ }
  return null
}

function Entry({ event }: { event: Activity }) {
  const href = itemHref(event.url)
  const when = new Date(event.occurred_at)
  return <li>
    <span className="activity-source">{event.source === 'neenmachine' ? <><span aria-hidden="true" title="neenmachine">nm</span><span className="sr-only">neenmachine</span></> : event.source}</span>
    {href ? <a className="activity-title" href={href}>{event.title}</a> : <span className="activity-title">{event.title}</span>}
    <time dateTime={event.occurred_at} title={date.format(when)}>{clock.format(when)}</time>
  </li>
}

function Timeline({ query, initial }: { query: string; initial?: EventPage }) {
  const [page, setPage] = useState(initial)
  const [pending, setPending] = useState<{ before?: string } | null>(initial ? null : {})
  const [failed, setFailed] = useState(false)

  useEffect(() => {
    if (!pending) return
    const controller = new AbortController()
    void loadEvents(query, controller.signal, pending.before).then(next => {
      if (controller.signal.aborted) return
      setPage(previous => pending.before && previous ? { ...next, events: [...previous.events, ...next.events] } : next)
      setPending(null)
    }).catch(() => {
      if (controller.signal.aborted) return
      setFailed(true)
      setPending(null)
    })
    return () => controller.abort()
  }, [query, pending])

  function loadMore() {
    setFailed(false)
    setPending({ before: page?.next ?? undefined })
  }

  return <>
    {page && (page.events.length === 0 ? <p className="muted" role="status">
      {query ? 'no activity matches. try a different search or filter.' : 'no activity yet. events appear here after a source polls.'}
    </p> : [...dayGroups(page.events)].map(([day, events]) => <section key={day}>
      <h2>{day}</h2>
      <ul className="activity-entries">{events.map(event => <Entry key={event.id} event={event} />)}</ul>
    </section>))}
    {failed && <p role="alert">{page ? 'older activity is unavailable.' : 'activity is unavailable.'}{' '}
      <button type="button" className="text-action" onClick={loadMore}>retry</button>
    </p>}
    {!page && pending && <p className="muted" role="status">loading activity…</p>}
    {page?.next && !failed && <p><button type="button" className="text-action" disabled={!!pending} onClick={loadMore}>
      {pending ? 'loading older activity…' : 'older'}
    </button></p>}
  </>
}

export function Component() {
  const { sources, kinds, initial } = useLoaderData<typeof loader>()
  const [source, setSource] = useState<SourceName | ''>('')
  const [kind, setKind] = useState('')
  const [search, setSearch] = useState('')
  const [q, setQ] = useState('')
  useEffect(() => {
    const timer = window.setTimeout(() => setQ(search.trim()), 250)
    return () => window.clearTimeout(timer)
  }, [search])

  const options = source ? kinds[source] : [...new Set(sourceNames.flatMap(name => kinds[name]))]
  const query = new URLSearchParams()
  if (source) query.set('source', source)
  if (kind) query.set('kind', kind)
  if (q) query.set('q', q)
  const filter = query.toString()

  return <main className="activity">
    <title>activity · neenmachine</title>
    <h1>activity</h1>
    <div className="activity-sources meta" role="group" aria-label="source status">
      {sources.map(source => <PollStatus key={source.name} source={source} />)}
    </div>
    <div className="activity-filters" role="search" aria-label="activity">
      <input type="search" aria-label="search titles" placeholder="search titles" value={search} onChange={e => setSearch(e.target.value)} />
      <select aria-label="source" value={source} onChange={e => {
        const next = e.target.value as SourceName | ''
        setSource(next)
        if (next && !kinds[next].includes(kind)) setKind('')
      }}>
        <option value="">all sources</option>
        {sourceNames.map(name => <option key={name}>{name}</option>)}
      </select>
      <select aria-label="event kind" value={kind} onChange={e => setKind(e.target.value)}>
        <option value="">all kinds</option>
        {options.map(value => <option key={value} value={value}>{kindLabels.get(value) ?? value.replaceAll('_', ' ')}</option>)}
      </select>
    </div>
    <Timeline key={filter} query={filter} initial={filter ? undefined : initial} />
  </main>
}
