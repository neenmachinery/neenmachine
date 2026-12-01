import { useEffect } from 'react'
import { Link, type LoaderFunctionArgs, useLoaderData, useRevalidator } from 'react-router'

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

type Snapshot = {
  checked_at: string
  error: string | null
  services: Service[]
  revision: string
}

export async function loadDashboard({ request }: LoaderFunctionArgs): Promise<Snapshot> {
  const response = await fetch('/api/services', { signal: request.signal, cache: 'no-store' })
  if (!response.ok) throw new Error('dashboard request failed')
  return response.json()
}

const date = new Intl.DateTimeFormat(undefined, {
  weekday: 'short', day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit', timeZoneName: 'short',
})

function Time({ iso }: { iso: string }) {
  return <time dateTime={iso}>{date.format(new Date(iso))}</time>
}

function ServiceCard({ service }: { service: Service }) {
  const { name, route, health, schedule } = service
  const label = <><span>{name}</span> <code>{route}</code></>
  return (
    <li className="service-card">
      <div className="service-row">
        <h2>{route === '/' ? <Link to="/">{label}</Link> : <a href={route}>{label}</a>}</h2>
        <span className={`health ${health.state}`}>
          {health.state} <span>{health.latency_ms === null ? health.detail : `${health.latency_ms} ms`}</span>
        </span>
      </div>
      {schedule.length > 0 && (
        <ul className="jobs">
          {schedule.map((job) => (
            <li key={job.name}>
              <strong>{job.name}</strong> <code>{job.cron}</code>
              <dl>
                <div>
                  <dt>last run</dt>
                  <dd>
                    {job.last_run_at ? <><Time iso={job.last_run_at} /> <span className={job.status === 'ok' ? 'up' : 'down'}>{job.status}</span></>
                      : job.status === 'unreadable' ? 'history unreadable' : 'never run'}
                  </dd>
                </div>
                <div><dt>next run</dt><dd><Time iso={job.next_run_at} /></dd></div>
              </dl>
            </li>
          ))}
        </ul>
      )}
    </li>
  )
}

export function Dashboard() {
  const { checked_at, error, services, revision } = useLoaderData<typeof loadDashboard>()
  const { revalidate, state } = useRevalidator()
  useEffect(() => {
    const timer = window.setInterval(() => void revalidate(), 30_000)
    return () => window.clearInterval(timer)
  }, [revalidate])

  return (
    <>
      <header>
        <nav aria-label="services">
          <Link to="/" aria-current="page">neenmachine</Link>
          {services.filter(({ route }) => route !== '/').map(({ name, route }) => <a key={name} href={route}>{name}</a>)}
        </nav>
      </header>
      <main>
        <div className="page-heading">
          <h1>services</h1>
          <button type="button" onClick={() => void revalidate()} disabled={state === 'loading'}>
            {state === 'loading' ? 'checking…' : 'refresh'}
          </button>
        </div>
        {error ? <p className="error" role="alert">cannot read the service manifests: {error}. fix the manifest, then refresh.</p> : (
          <>
            <p className="snapshot">
              {services.filter(({ health }) => health.state === 'up').length} of {services.length} up <span>·</span> checked <Time iso={checked_at} />
            </p>
            {services.length === 0 ? <p>no services yet. add one under <code>services/&lt;name&gt;/service.toml</code>.</p> : (
              <ul className="services">{services.map((service) => <ServiceCard key={service.name} service={service} />)}</ul>
            )}
          </>
        )}
      </main>
      <footer><small>neenmachine <span>·</span> <code title="deployed git revision">{revision}</code></small></footer>
    </>
  )
}
