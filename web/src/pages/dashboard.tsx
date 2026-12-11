import { SkeletonPage } from '../Skeleton'
import { useQuery } from '@tanstack/react-query'
import { Link } from 'react-router'
import { ListDetail } from '../ListDetail'
import { Ago, date, Time } from '../Time'
import { size } from '../size'
import { buttonStyle, Button, RouteActions, PageState, factsStyle } from '../ui'
import { dashboardQuery, type Disk, type Job, type Service, type Storage } from './dashboardQuery'

const failed = (job: Job) => job.last_run_at !== null && job.status !== 'ok'

// "in 4 min", "in 3 h", then the date; the full time is on hover.
function Until({ iso }: { iso: string }) {
  const minutes = Math.ceil((new Date(iso).getTime() - Date.now()) / 60_000)
  const hours = Math.round(minutes / 60)
  const text = minutes < 1 ? 'now' : minutes < 60 ? `in ${minutes} min` : hours < 24 ? `in ${hours} h` : date.format(new Date(iso))
  return <time dateTime={iso} title={date.format(new Date(iso))}>{text}</time>
}

function StatusGlyph({ state }: { state: string }) {
  const [tone, shape] = state === 'up' ? ['text-positive', <circle cx="8" cy="8" r="4" fill="currentColor" />]
    : state === 'down' ? ['text-danger', <><circle cx="8" cy="8" r="6.25" fill="currentColor" /><path d="M6 6l4 4M10 6l-4 4" stroke="var(--color-canvas)" strokeWidth="1.5" strokeLinecap="round" /></>]
    : ['text-muted', <circle cx="8" cy="8" r="5.5" fill="none" stroke="currentColor" strokeWidth="1.5" strokeDasharray="2.5 2" />]
  return <svg className={`shrink-0 ${tone}`} viewBox="0 0 16 16" width="16" height="16" role="img" aria-label={state}>{shape}</svg>
}

// The row's last-run cell: a failed job wins; otherwise the most recent run of any job.
function LastRun({ schedule }: { schedule: Job[] }) {
  if (schedule.length === 0) return <span className="cell truncate text-end text-[12px] text-muted w-44 pr-[16px] text-left [@media(max-width:700px)]:w-auto">no schedule</span>
  const bad = schedule.find(failed)
  if (bad) return <span className="cell truncate text-end text-[12px] text-muted w-44 pr-[16px] text-left [@media(max-width:700px)]:w-auto"><Link className="min-h-target-coarse -mx-[.35rem] -my-3 border-0 bg-transparent px-[.35rem] py-3 text-muted [font:inherit] underline decoration-line-strong underline-offset-[.2em] cursor-pointer touch-manipulation hover:enabled:text-fg hover:enabled:decoration-current active:enabled:text-fg disabled:no-underline disabled:cursor-progress run-issues relative inline-block pointer-events-auto align-middle box-border min-h-0 min-w-(--spacing-target-coarse) max-w-[min(100%,45vw)] px-[3px] py-0 m-0 leading-(--spacing-row) overflow-hidden text-ellipsis text-danger focus-visible:outline-offset-[-2px]" to="/activity?kind=operational"
    aria-label={`${bad.name} ${bad.status} — view operational issues`}>{bad.name} {bad.status}</Link></span>
  const runs = schedule.flatMap(({ last_run_at }) => (last_run_at ? [last_run_at] : []))
    .sort((a, b) => Date.parse(a) - Date.parse(b))
  if (runs.length) return <span className="cell truncate text-end text-[12px] text-muted w-44 pr-[16px] text-left [@media(max-width:700px)]:w-auto">ran <Ago iso={runs[runs.length - 1]} /></span>
  return <span className="cell truncate text-end text-[12px] text-muted w-44 pr-[16px] text-left [@media(max-width:700px)]:w-auto">{schedule.some(({ status }) => status === 'unreadable') ? 'history unreadable' : 'not run yet'}</span>
}

function NextRun({ schedule }: { schedule: Job[] }) {
  const next = schedule.flatMap(({ next_run_at }) => (next_run_at ? [next_run_at] : []))
    .sort((a, b) => Date.parse(a) - Date.parse(b))[0]
  return <span className="cell truncate text-end text-[12px] text-muted w-28 pr-[16px] text-left [@media(max-width:700px)]:hidden [@container(max-width:600px)]:hidden">{next && <>next <Until iso={next} /></>}</span>
}

function JobFacts({ job }: { job: Job }) {
  return (
    <section>
      <h3 className="mt-6 mb-0 mx-0 text-[13px]">{job.name}</h3>
      <dl className={`${factsStyle} [&&]:grid-cols-[5.5rem_minmax(0,1fr)] [&&]:mt-2 [&&]:mb-4`}>
        <div><dt>cron</dt><dd><code>{job.cron}</code></dd></div>
        <div><dt>last run</dt><dd>{job.last_run_at ? <><Time iso={job.last_run_at} /><span className={failed(job) ? 'text-danger' : 'muted'}> · {job.status}</span></>
          : job.status === 'unreadable' ? 'history unreadable' : 'not run yet'}</dd></div>
        {job.next_run_at && <div><dt>next run</dt><dd><Time iso={job.next_run_at} /></dd></div>}
      </dl>
    </section>
  )
}

function ServicePanel({ service, revision }: { service: Service | undefined; revision: string }) {
  if (!service) return <p className="text-muted">this service is no longer in the manifest list.</p>
  const { name, route, health, schedule } = service
  return (
    <div>
      <h2>{name}</h2>
      <dl className={`${factsStyle} [&&]:grid-cols-[5.5rem_minmax(0,1fr)] [&&]:my-4`}>
        <div><dt>health</dt><dd>{health.state === 'down' ? <strong className="text-danger">down{health.detail && <>: {health.detail}</>}</strong>
          : <>{health.state}{health.latency_ms !== null && <span className="text-muted">, answered in {health.latency_ms} ms</span>}</>}</dd></div>
        <div><dt>route</dt><dd><code>{route}</code></dd></div>
        {name === 'dashboard' && revision && <div><dt>deployed</dt><dd><code>{revision}</code></dd></div>}
      </dl>
      {schedule.length ? schedule.map((job) => <JobFacts key={job.name} job={job} />) : <p className="text-muted">no scheduled jobs.</p>}
      <Link data-primitive="" data-ui="button" className={`${buttonStyle} button mt-5 min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`} to={route} viewTransition>open {route}</Link>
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
  const { data, error, isFetching, isPaused, refetch } = useQuery({ ...dashboardQuery, refetchInterval: 30_000 })
  const refresh = <Button className="ghost" onClick={() => void refetch({ cancelRefetch: false })} busy={isFetching} disabled={isPaused}>
    {isPaused ? 'offline' : isFetching ? 'checking…' : error ? 'retry' : 'refresh'}
  </Button>
  if (!data && (isPaused || !error)) return <SkeletonPage name="home" shape="home" actions={refresh}
    status={isPaused ? 'offline. waiting for the connection.' : 'loading home…'}
    error={isPaused && <p className="list-note m-0 px-gutter py-3" aria-hidden="true">offline. waiting for the connection.</p>} />
  if (!data) return <PageState title="home" role="alert" message={error?.message} action={refresh} />

  const { checked_at, services, storage, revision } = data
  const down = services.filter(({ health }) => health.state === 'down').length

  return (
    <main className="home flex h-full max-w-none flex-col p-0 [&>.list-detail]:min-h-0 [&>.list-detail]:flex-1 [&>.list-detail>.list-column]:h-full [&>.list-detail>.list-column]:overflow-auto">
      <title>home · neenmachine</title>
      <RouteActions title="home">
        <span className="whitespace-nowrap text-[12px] text-muted">checked <Ago iso={checked_at} /></span>
        {refresh}
      </RouteActions>
      {/* The page's answer first: how many services are down, then free space. */}
      <p className="list-note m-0 px-gutter py-3 text-muted home-summary border-b border-line-soft py-[8px] text-[12px]">
        {down ? <><strong className="font-medium text-danger">{down} down</strong>, {services.length - down} up</> : `all ${services.length} up`}
        {' · '}{storageText(storage)}
      </p>
      {isPaused ? <p className="list-note m-0 px-gutter py-3" role="status">offline. showing the last check.</p>
        : error && <p className="list-note m-0 px-gutter py-3" role="alert">{error.message} showing the last check.</p>}
      {services.length === 0 ? <p className="list-note m-0 px-gutter py-3 text-muted">no services yet. add one under <code>services/&lt;name&gt;/service.toml</code>.</p>
        : <ListDetail
          items={services.map((service) => ({ ...service, id: service.name }))}
          title={({ name, route, health }) => <><StatusGlyph state={health.state} /><span className="row-title truncate">{name}</span><span className="truncate font-normal text-muted [@media(max-width:700px)]:hidden">{route}</span></>}
          meta={({ schedule, health }) => <>
            <LastRun schedule={schedule} />
            <NextRun schedule={schedule} />
            <span className={`cell truncate text-end text-[12px] text-muted w-12 ${health.state === 'down' ? 'text-danger' : ''}`}>{health.state}</span>
          </>}
          href={({ route }) => route}
          panel={(_, service) => <ServicePanel service={service} revision={revision} />}
 />}
    </main>
  )
}
