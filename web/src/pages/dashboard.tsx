import { useQuery } from '@tanstack/react-query'
import { useEffect, useRef } from 'react'
import { Link, useLocation } from 'react-router'
import { Time } from '../Time'
import { size } from '../size'
import { useUrlParams } from '../urlParams'
import { focusStyle, Button, PageHeader, Glyph, Facts, ListRow, Meter, StatGrid } from '../ui'
import { dashboardQuery, type Job, type Service, type Storage } from './dashboardQuery'

const failed = (job: Job) => job.last_run_at !== null && job.status !== 'ok'
const unreadable = (job: Job) => job.status === 'unreadable'

const serviceGlyph: Record<string, string> = { activity: 'audio', agent: 'terminal', artifacts: 'folder', board: 'table', dashboard: 'terminal', documents: 'file', media: 'video', relay: 'open-page', tasks: 'done' }

const groupHeading = 'm-0 flex h-[48px] items-center bg-toolbar px-[16px] font-mono text-sm font-semibold'
const detailHeading = 'mx-0 mt-5 mb-2 font-mono text-2xs text-muted'
const problemLink = `${focusStyle} inline-flex min-h-target-pointer items-center text-danger underline decoration-current underline-offset-[.2em] [@media(max-width:700px),(any-pointer:coarse)]:min-h-target-coarse`

// One volume reads as one value; separate devices get a label each.
export function storageVolumes({ data, artifacts, shared }: Storage) {
  return shared ? [['Shared volume', data]] as const : [['Data', data], ['Artifacts', artifacts]] as const
}

// A row names only what is wrong: a down service, a failed job, or run history that cannot be read.
function Problems({ service, retry }: { service: Service; retry: () => void }) {
  const { name, health, schedule } = service
  const bad = schedule.filter(failed)
  const lost = schedule.some(unreadable)
  if (health.state !== 'down' && !bad.length && !lost) return null
  // On a phone the problems take their own line under the name; wider, they wrap below only when they do not fit beside it.
  return <span className="ml-auto flex min-w-0 flex-wrap items-center justify-end gap-x-3 font-mono max-[700px]:ml-0 max-[700px]:basis-full max-[700px]:justify-start max-[700px]:pb-2 max-[700px]:pl-[44px] text-2xs/[15px] text-danger">
    {health.state === 'down' && <span>down{health.detail && ` · ${health.detail}`}</span>}
    {bad.map((job) => <Link key={job.name} className={problemLink} to="/activity?kind=operational"
      aria-label={`${job.name} ${job.status} — view operational issues`}>{job.name} {job.status}</Link>)}
    {lost && <span>run history unreadable</span>}
    {health.state === 'down' && <Button className="ghost" aria-label={`retry ${name}`} onClick={retry}>retry</Button>}
  </span>
}

function JobLine({ job }: { job: Job }) {
  return <>
    <code>{job.cron}</code>
    {' · '}{job.last_run_at ? <>ran <Time iso={job.last_run_at} /> <span className={failed(job) ? 'text-danger' : 'text-muted'}>{job.status}</span></>
      : <span className="text-muted">{unreadable(job) ? 'history unreadable' : 'not run yet'}</span>}
    {job.next_run_at && <>{' · '}next <Time iso={job.next_run_at} /></>}
  </>
}

// Inspection, not content: storage, the deployed revision, and each service's probe, route, and schedule.
// `/?id=<service>` (a saved inspection link) opens it on that service's section; any other home URL closes it.
function Details({ services, storage, checkedAt, revision }: { services: Service[]; storage: Storage; checkedAt: string; revision: string }) {
  const params = useUrlParams()
  const { key } = useLocation()
  const target = services.find(({ name }) => name === params.get('id'))?.name
  const root = useRef<HTMLDetailsElement>(null)
  useEffect(() => {
    const details = root.current!
    details.open = !!target
    const section = target && [...details.querySelectorAll('section')].find((node) => node.dataset.service === target)
    if (!section) return
    section.scrollIntoView({ block: 'start' })
    section.focus({ preventScroll: true })
  }, [key, target])
  return <details ref={root} className="group mt-6 font-mono">
    <summary className="flex min-h-row w-fit cursor-pointer list-none items-center gap-2 px-4 text-2xs text-muted [&::-webkit-details-marker]:hidden">
      <span className="shrink-0 group-open:rotate-90"><Glyph name="chevron" /></span>details
    </summary>
    <div className="px-4 pb-2">
      <h3 className={detailHeading}>storage</h3>
      {storage.data || storage.artifacts ? <StatGrid rows={storageVolumes(storage).map(([label, disk]) => [label, disk ? <>
        {size(disk.free)} <span className="text-2xs/[15px] text-muted">free</span>
        <span className="block pb-2 text-2xs/[15px] text-muted">{size(disk.total)} total</span>
        <Meter label={`${label} used`} value={disk.total - disk.free} max={disk.total} />
      </> : <span className="text-sm text-muted">unavailable</span>])} />
        : <p className="m-0 text-sm text-muted">storage unavailable</p>}
      <p className="mb-0 mt-2 text-2xs/[15px] text-muted">checked {checkedAt ? <Time iso={checkedAt} /> : 'unavailable'}</p>
      <Facts className="mb-0! mt-4!" rows={[['deployed', revision ? <code>{revision}</code> : null]]} />
      {services.map(({ name, route, health, schedule }) => <section key={name} data-service={name} tabIndex={-1} className="scroll-mt-6 outline-none">
        <h3 className={detailHeading}>{name}</h3>
        <Facts className="my-0!" rows={[
          ['health', <>{health.state}{health.latency_ms != null && <span className="text-muted"> · answered in {health.latency_ms} ms</span>}
            {health.detail && <span className="text-danger"> · {health.detail}</span>}</>],
          ['route', <code>{route}</code>],
          ...schedule.map((job) => [job.name, <JobLine job={job} />] as const),
        ]} />
      </section>)}
    </div>
  </details>
}

export function Component() {
  const { data, error, isFetching, isPaused, refetch } = useQuery({ ...dashboardQuery, refetchInterval: 30_000 })
  const retry = () => void refetch({ cancelRefetch: false })
  const refresh = <Button className="ghost px-[14px] [@media(max-width:700px)]:min-h-target-coarse" onClick={retry} busy={isFetching} disabled={isPaused}>
    <svg className="shrink-0" viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" aria-hidden="true"><path d="M14 7a6 6 0 1 0-.6 4M14 2v5H9" /></svg>
    {isPaused ? 'Offline' : isFetching ? 'Checking…' : error ? 'Retry' : 'Refresh'}
  </Button>
  const services = data?.services ?? []

  return (
    <main className="home mx-auto box-border flex w-full max-w-data flex-col px-[48px] pt-6 pb-8 max-[900px]:px-[20px] max-[700px]:pt-3">
      <title>home · neenmachine</title>
      <PageHeader title="Home" description={null} action={refresh} />
      {isPaused ? <p className="list-note my-2 text-muted" role="status">{data ? 'offline. showing the last check.' : 'offline. waiting for the connection.'}</p>
        : error && <p className="list-note my-2 text-danger" role="alert">{error.message}{data && ' showing the last check.'}</p>}
      <section className="mt-2 [@media(max-width:700px)]:mt-1" aria-labelledby="home-services">
        <h2 className={groupHeading} id="home-services">Services</h2>
        {data ? services.length ? <ul className="rows m-0 list-none p-0">
          {services.map((service) => <li key={service.name} className="row flex min-h-[54px] flex-wrap items-center gap-x-3 pr-3 odd:bg-stripe [@media(hover:hover)_and_(pointer:fine)]:hover:bg-hover">
            <ListRow className="flex min-h-[54px] min-w-0 flex-auto items-center max-[700px]:basis-full gap-3 px-4 font-mono text-sm font-semibold text-fg no-underline" to={service.route} end aria-current={false} viewTransition>
              <Glyph name={serviceGlyph[service.name] ?? 'terminal'} /><span className="row-title min-w-0 wrap-anywhere">{service.name}</span>
            </ListRow>
            <Problems service={service} retry={retry} />
          </li>)}
        </ul> : <p className="list-note m-0 px-4 py-3 text-muted">no services yet.</p>
          : !error && <>
            <p className="sr-only" role="status">loading home…</p>
            <div className="[&>div:nth-child(odd)]:bg-stripe [&>div]:flex [&>div]:h-[54px] [&>div]:items-center [&>div]:px-4" aria-hidden="true">
              {Array.from({ length: 7 }, (_, i) => <div key={i}><span className="h-2 w-24 bg-line-strong" /></div>)}
            </div>
          </>}
      </section>
      {data && <Details services={services} storage={data.storage} checkedAt={data.checked_at} revision={data.revision} />}
    </main>
  )
}
