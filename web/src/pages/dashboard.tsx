import { useEffect } from 'react'
import { Link, type LoaderFunctionArgs, type ShouldRevalidateFunctionArgs, useLoaderData, useRevalidator } from 'react-router'
import { readJson } from '../api'
import { ListDetail } from '../ListDetail'
import { Ago, date, Time } from '../Time'
import { size } from '../size'
import { PageHeader } from '../ui'

type Job = {
  name: string
  cron: string
  last_run_at: string | null
  status: string | null
  next_run_at: string | null
}

type Service = {
  name: string
  route: string
  health: { state: string; latency_ms: number | null; detail: string | null }
  schedule: Job[]
}

type Disk = { total: number; free: number } | null
type Storage = { data: Disk; artifacts: Disk; shared: boolean | null }

type Snapshot = {
  checked_at: string
  error: string | null
  services: Service[]
  storage: Storage
  revision: string
}

export async function loader({ request }: LoaderFunctionArgs): Promise<Snapshot> {
  const response = await fetch('/api/services', { signal: request.signal, cache: 'no-store' })
  const body = await readJson<Snapshot>(response, (body) => Array.isArray(body?.services))
  return { ...body, storage: storageOf(body.storage) }
}

// Moving the selection (`?id=`) keeps the loaded snapshot; the refresh button and the timer reload it.
export function shouldRevalidate({ currentUrl, nextUrl, defaultShouldRevalidate }: ShouldRevalidateFunctionArgs) {
  return currentUrl.pathname === nextUrl.pathname && currentUrl.search !== nextUrl.search ? false : defaultShouldRevalidate
}

// An older backend (mid-deploy) sends no storage; bad values must not take the whole page down.
const diskOf = (disk: any): Disk =>
  Number.isFinite(disk?.total) && Number.isFinite(disk?.free) ? { total: disk.total, free: disk.free } : null
const storageOf = (storage: any): Storage => ({
  data: diskOf(storage?.data),
  artifacts: diskOf(storage?.artifacts),
  shared: typeof storage?.shared === 'boolean' ? storage.shared : null,
})

const failed = (job: Job) => job.last_run_at !== null && job.status !== 'ok'

// "in 4 min", "in 3 h", then the date; the full time is on hover.
function Until({ iso }: { iso: string }) {
  const minutes = Math.ceil((new Date(iso).getTime() - Date.now()) / 60_000)
  const hours = Math.round(minutes / 60)
  const text = minutes < 1 ? 'now' : minutes < 60 ? `in ${minutes} min` : hours < 24 ? `in ${hours} h` : date.format(new Date(iso))
  return <time dateTime={iso} title={date.format(new Date(iso))}>{text}</time>
}

function StatusGlyph({ state }: { state: string }) {
  const [tone, shape] = state === 'up' ? ['green', <circle cx="8" cy="8" r="4" fill="currentColor" />]
    : state === 'down' ? ['red', <><circle cx="8" cy="8" r="6.25" fill="currentColor" /><path d="M6 6l4 4M10 6l-4 4" stroke="var(--bg)" strokeWidth="1.5" strokeLinecap="round" /></>]
    : ['grey', <circle cx="8" cy="8" r="5.5" fill="none" stroke="currentColor" strokeWidth="1.5" strokeDasharray="2.5 2" />]
  return <svg className={`glyph ${tone}`} viewBox="0 0 16 16" width="16" height="16" role="img" aria-label={state}>{shape}</svg>
}

// The row's last-run cell: a failed job wins; otherwise the most recent run of any job.
function LastRun({ schedule }: { schedule: Job[] }) {
  if (schedule.length === 0) return <span className="cell run faint">no schedule</span>
  const bad = schedule.find(failed)
  if (bad) return <span className="cell run"><Link className="text-action failed run-issues" to="/activity?kind=operational"
    aria-label={`${bad.name} ${bad.status} — view operational issues`}>{bad.name} {bad.status}</Link></span>
  const runs = schedule.flatMap(({ last_run_at }) => (last_run_at ? [last_run_at] : []))
    .sort((a, b) => Date.parse(a) - Date.parse(b))
  if (runs.length) return <span className="cell run">ran <Ago iso={runs[runs.length - 1]} /></span>
  return <span className="cell run">{schedule.some(({ status }) => status === 'unreadable') ? 'history unreadable' : 'not run yet'}</span>
}

function NextRun({ schedule }: { schedule: Job[] }) {
  const next = schedule.flatMap(({ next_run_at }) => (next_run_at ? [next_run_at] : []))
    .sort((a, b) => Date.parse(a) - Date.parse(b))[0]
  return <span className="cell next">{next && <>next <Until iso={next} /></>}</span>
}

function JobFacts({ job }: { job: Job }) {
  return (
    <section className="job">
      <h3>{job.name}</h3>
      <dl className="facts">
        <div><dt>cron</dt><dd><code>{job.cron}</code></dd></div>
        <div><dt>last run</dt><dd>{job.last_run_at ? <><Time iso={job.last_run_at} /><span className={failed(job) ? 'failed' : 'muted'}> · {job.status}</span></>
          : job.status === 'unreadable' ? 'history unreadable' : 'not run yet'}</dd></div>
        {job.next_run_at && <div><dt>next run</dt><dd><Time iso={job.next_run_at} /></dd></div>}
      </dl>
    </section>
  )
}

function ServicePanel({ service, revision }: { service: Service | undefined; revision: string }) {
  if (!service) return <p className="muted">this service is no longer in the manifest list.</p>
  const { name, route, health, schedule } = service
  return (
    <div className="service-detail">
      <h2>{name}</h2>
      <dl className="facts">
        <div><dt>health</dt><dd>{health.state === 'down' ? <strong className="failed">down{health.detail && <>: {health.detail}</>}</strong>
          : <>{health.state}{health.latency_ms !== null && <span className="muted">, answered in {health.latency_ms} ms</span>}</>}</dd></div>
        <div><dt>route</dt><dd><code>{route}</code></dd></div>
        {name === 'dashboard' && revision && <div><dt>deployed</dt><dd><code>{revision}</code></dd></div>}
      </dl>
      {schedule.length ? schedule.map((job) => <JobFacts key={job.name} job={job} />) : <p className="muted">no scheduled jobs.</p>}
      <Link className="button" to={route} viewTransition>open {route}</Link>
    </div>
  )
}

const free = (disk: Disk) => (disk ? `${size(disk.free)} free of ${size(disk.total)}` : 'unknown')

// One volume reads as one value; separate devices get a label each.
export function storageText({ data, artifacts, shared }: Storage) {
  if (!data && !artifacts) return 'storage unknown'
  if (shared) return `storage: ${free(data)}`
  return `data ${free(data)} · artifacts ${free(artifacts)}`
}

export function Component() {
  const { checked_at, error, services, storage, revision } = useLoaderData<typeof loader>()
  const { revalidate, state } = useRevalidator()
  useEffect(() => {
    const timer = window.setInterval(() => void revalidate(), 30_000)
    return () => window.clearInterval(timer)
  }, [revalidate])
  const down = services.filter(({ health }) => health.state === 'down').length

  return (
    <main className="home">
      <title>home · neenmachine</title>
      <PageHeader title="home">
        <span className="checked">checked <Ago iso={checked_at} /></span>
        <button type="button" className="button ghost" onClick={() => void revalidate()} disabled={state === 'loading'}>
          {state === 'loading' ? 'checking…' : 'refresh'}
        </button>
      </PageHeader>
      {/* The page's answer first: how many services are down, then free space. */}
      <p className="list-note muted home-summary">
        {error ? 'services unknown' : down ? <><strong className="failed">{down} down</strong>, {services.length - down} up</> : `all ${services.length} up`}
        {' · '}{storageText(storage)}
      </p>
      {error ? <p className="list-note" role="alert">cannot read the service manifests: {error}. fix the manifest, then refresh.</p>
        : services.length === 0 ? <p className="list-note muted">no services yet. add one under <code>services/&lt;name&gt;/service.toml</code>.</p>
        : <ListDetail
          items={services.map((service) => ({ ...service, id: service.name }))}
          title={({ name, route, health }) => <><StatusGlyph state={health.state} /><span className="row-title">{name}</span><span className="route">{route}</span></>}
          meta={({ schedule, health }) => <>
            <LastRun schedule={schedule} />
            <NextRun schedule={schedule} />
            <span className={health.state === 'down' ? 'cell health failed' : 'cell health'}>{health.state}</span>
          </>}
          href={({ route }) => route}
          panel={(_, service) => <ServicePanel service={service} revision={revision} />}
        />}
    </main>
  )
}
