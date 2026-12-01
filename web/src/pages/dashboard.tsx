import { useEffect } from 'react'
import { Link, type LoaderFunctionArgs, useLoaderData, useRevalidator } from 'react-router'
import { readJson } from '../api'
import { Ago, date } from '../Time'
import { size } from './artifacts'

type Job = {
  name: string
  cron: string
  last_run_at: string | null
  status: string | null
  next_run_at: string
}

type Service = {
  name: string
  route: string
  health: { state: 'up' | 'down'; latency_ms: number | null; detail: string | null }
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

// An older backend (mid-deploy) sends no storage; bad values must not take the whole page down.
const diskOf = (disk: any): Disk =>
  Number.isFinite(disk?.total) && Number.isFinite(disk?.free) ? { total: disk.total, free: disk.free } : null
const storageOf = (storage: any): Storage => ({
  data: diskOf(storage?.data),
  artifacts: diskOf(storage?.artifacts),
  shared: typeof storage?.shared === 'boolean' ? storage.shared : null,
})

// One entry per service, like a post in a blog index: the name, then one plain-language line.
// Healthy lines are muted; a down service or failed job switches to full text with the word in bold.
function ServiceEntry({ service }: { service: Service }) {
  const { name, route, health, schedule } = service
  const down = health.state === 'down'
  return (
    <li className={down ? 'down' : undefined}>
      <Link to={route}>{name}</Link>
      <p className="meta">
        {down ? <span className="down"><strong>down</strong>{health.detail && <> {health.detail}</>}</span>
          : <span title={health.latency_ms === null ? undefined : `answered in ${health.latency_ms} ms`}>up</span>}
        <span>{route}</span>
        {schedule.map((job) => <JobLine key={job.name} job={job} />)}
      </p>
    </li>
  )
}

function JobLine({ job }: { job: Job }) {
  const failed = job.last_run_at !== null && job.status !== 'ok'
  return (
    <span className={failed ? 'failed' : undefined} title={`runs on cron ${job.cron}, next ${date.format(new Date(job.next_run_at))}`}>
      {job.last_run_at ? <>{job.name} ran <Ago iso={job.last_run_at} />{failed && <>, <strong>{job.status}</strong></>}</>
        : job.status === 'unreadable' ? `${job.name} history unreadable` : `${job.name} has not run yet`}
    </span>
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
  const { checked_at, error, services, storage } = useLoaderData<typeof loader>()
  const { revalidate, state } = useRevalidator()
  useEffect(() => {
    const timer = window.setInterval(() => void revalidate(), 30_000)
    return () => window.clearInterval(timer)
  }, [revalidate])
  const down = services.filter(({ health }) => health.state === 'down').length

  return (
    <main>
      <title>neenmachine</title>
      <h1 className="sr-only">services</h1>
      <div className="summary">
        {error ? <span>services unknown</span> : down ? <span><strong>{down} down</strong>, {services.length - down} up</span> : <span>all {services.length} up</span>}
        <span>{storageText(storage)}</span>
        <span>checked <Ago iso={checked_at} /></span>
        <button type="button" className="text-action" onClick={() => void revalidate()} disabled={state === 'loading'}>
          {state === 'loading' ? 'checking…' : 'refresh'}
        </button>
      </div>
      {error ? <p className="alert" role="alert">cannot read the service manifests: {error}. fix the manifest, then refresh.</p>
        : services.length === 0 ? <p className="muted">no services yet. add one under <code>services/&lt;name&gt;/service.toml</code>.</p>
        : <ul className="entries">{services.map((service) => <ServiceEntry key={service.name} service={service} />)}</ul>}
    </main>
  )
}
