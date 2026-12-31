import { useQuery } from '@tanstack/react-query'
import { useEffect, useRef } from 'react'
import { Link, useLocation } from 'react-router'
import { Ago, Until } from '../Time'
import { size } from '../size'
import { useUrlParams } from '../urlParams'
import { focusStyle, Button, PageHeader, Glyph, HostPorts, ListRow } from '../ui'
import { dashboardQuery, type Job, type Service, type Storage } from './dashboardQuery'

const failed = (job: Job) => job.last_run_at !== null && job.status !== 'ok'
const unreadable = (job: Job) => job.status === 'unreadable'

const serviceGlyph: Record<string, string> = { activity: 'audio', agent: 'terminal', artifacts: 'folder', board: 'table', dashboard: 'terminal', documents: 'file', media: 'video', relay: 'open-page', tasks: 'done' }

const groupHeading = 'm-0 flex h-[48px] items-center bg-toolbar px-[16px] font-mono text-sm font-semibold'
// The link keeps a full target, and its negative margin keeps the job line at text height. Two failed job lines in a
// row move apart by the rest of the target height, so their targets never overlap.
const failedLine = 'job-failed [.job-failed+&]:mt-[21px] [@media(max-width:700px),(any-pointer:coarse)]:[.job-failed+&]:mt-[25px]'
const problemLink = `${focusStyle} inline-flex min-h-target-pointer -my-[12.5px] items-center align-middle text-danger underline decoration-current underline-offset-[.2em] [@media(max-width:700px),(any-pointer:coarse)]:min-h-target-coarse [@media(max-width:700px),(any-pointer:coarse)]:-my-[14.5px]`
const percent = new Intl.NumberFormat(undefined, { style: 'percent', maximumFractionDigits: 0 })

// One volume reads as one value; separate devices get a label each.
export function storageVolumes({ data, artifacts, shared }: Storage) {
  return shared ? [['Shared volume', data]] as const : [['Data', data], ['Artifacts', artifacts]] as const
}

// Facts that belong to the platform, not to one service: the deployed revision, the check time, and the volumes.
function Snapshot({ storage, checkedAt, revision }: { storage: Storage; checkedAt: string; revision: string }) {
  return <p className="home-snapshot m-0 flex flex-wrap gap-x-[1.5ch] gap-y-1 px-4 py-2 font-mono text-2xs/[15px] text-muted">
    {revision && <span>platform <code className="text-fg" title={revision}>{revision.slice(0, 7)}</code></span>}
    <span>checked {checkedAt ? <Ago iso={checkedAt} /> : 'unavailable'}</span>
    {storage.data || storage.artifacts ? storageVolumes(storage).map(([label, disk]) => <span key={label}>
      {label.toLowerCase()} {disk && disk.total > 0 ? <><span className="text-fg">{size(disk.free)}</span> free of {size(disk.total)} · {percent.format(disk.free / disk.total)}</> : 'unavailable'}
    </span>) : <span>storage unavailable</span>}
  </p>
}

// A failed job links to the operational issues; a job that never ran and one whose history cannot be read differ.
function JobLine({ job }: { job: Job }) {
  return <li className={`min-w-0 wrap-anywhere${failed(job) ? ` ${failedLine}` : ''}`}>
    <span className="text-fg">{job.name}</span>{' · '}<code>{job.cron}</code>{' · '}
    {job.last_run_at ? <>ran <Ago iso={job.last_run_at} />{' '}{failed(job)
      ? <Link className={problemLink} to="/activity?kind=operational" aria-label={`${job.name} ${job.status} — view operational issues`}>{job.status}</Link>
      : <span>{job.status}</span>}</>
      : <span className={unreadable(job) ? 'text-danger' : undefined}>{unreadable(job) ? 'history unreadable' : 'not run yet'}</span>}
    {job.next_run_at && <>{' · '}next <Until iso={job.next_run_at} /></>}
  </li>
}

// `/?id=<service>` (a saved link) scrolls to and focuses that service's row once per navigation, also when the data
// arrives late. A plain or unknown id leaves focus alone, and a poll never moves it.
function useServiceTarget(services: Service[]) {
  const params = useUrlParams()
  const { key } = useLocation()
  const target = services.find(({ name }) => name === params.get('id'))?.name
  const list = useRef<HTMLUListElement>(null)
  useEffect(() => {
    const row = target && [...list.current?.children ?? []].find((node) => (node as HTMLElement).dataset.service === target) as HTMLElement | undefined
    if (!row) return
    row.scrollIntoView({ block: 'start' })
    row.focus({ preventScroll: true })
  }, [key, target])
  return list
}

// On a phone the state and retry take their own line under the name, so a down service's name keeps the full width.
function ServiceRow({ service, retry }: { service: Service; retry: () => void }) {
  const { name, route, health, schedule } = service
  const down = health.state === 'down'
  return <li data-service={name} tabIndex={-1} className="row grid scroll-mt-6 grid-cols-[minmax(0,16rem)_minmax(0,12rem)_minmax(0,1fr)] items-start gap-x-3 pr-3 outline-none odd:bg-stripe max-[900px]:grid-cols-[minmax(0,1fr)_auto] max-[700px]:grid-cols-1 [@media(hover:hover)_and_(pointer:fine)]:hover:bg-hover">
    <ListRow className="flex min-h-[54px]! min-w-0 items-center gap-3 px-4 font-mono text-sm font-semibold text-fg no-underline" to={route} end aria-current={false} viewTransition>
      <Glyph name={serviceGlyph[name] ?? 'terminal'} /><span className="row-title min-w-0 wrap-anywhere">{name}</span>
    </ListRow>
    <span className={`flex min-h-[54px] min-w-0 flex-wrap items-center gap-x-3 font-mono text-2xs/[15px] wrap-anywhere ${down ? 'text-danger' : 'text-muted'} max-[900px]:justify-end max-[700px]:min-h-0 max-[700px]:justify-start max-[700px]:pb-3 max-[700px]:pl-[44px]`}>
      <span>{health.state}{health.detail && <> · <HostPorts text={health.detail} /></>}</span>
      {down && <Button className="ghost" aria-label={`retry ${name}`} onClick={retry}>retry</Button>}
    </span>
    {schedule.length > 0 && <ul className="m-0 flex min-w-0 list-none flex-col justify-center gap-1 p-0 py-[19.5px] font-mono text-2xs/[15px] text-muted max-[900px]:col-span-full max-[900px]:pt-0 max-[900px]:pb-3 max-[900px]:pl-[44px]">
      {schedule.map((job) => <JobLine key={job.name} job={job} />)}
    </ul>}
  </li>
}

export function Component() {
  const { data, error, isFetching, isPaused, refetch } = useQuery({ ...dashboardQuery, refetchInterval: 30_000 })
  const retry = () => void refetch({ cancelRefetch: false })
  const refresh = <Button className="ghost px-[14px] [@media(max-width:700px)]:min-h-target-coarse" onClick={retry} busy={isFetching} disabled={isPaused}>
    <svg className="shrink-0" viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" aria-hidden="true"><path d="M14 7a6 6 0 1 0-.6 4M14 2v5H9" /></svg>
    {isPaused ? 'Offline' : isFetching ? 'Checking…' : error ? 'Retry' : 'Refresh'}
  </Button>
  const services = data?.services ?? []
  const list = useServiceTarget(services)

  return (
    <main className="home mx-auto box-border flex w-full max-w-data flex-col px-[48px] pt-6 pb-8 max-[900px]:px-[20px] max-[700px]:pt-3">
      <title>home · neenmachine</title>
      <PageHeader title="Home" description={null} action={refresh} />
      {isPaused ? <p className="list-note my-2 text-muted" role="status">{data ? 'offline. showing the last check.' : 'offline. waiting for the connection.'}</p>
        : error && <p className="list-note my-2 text-danger" role="alert">{error.message}{data && ' showing the last check.'}</p>}
      {data && <Snapshot storage={data.storage} checkedAt={data.checked_at} revision={data.revision} />}
      <section className="mt-2 [@media(max-width:700px)]:mt-1" aria-labelledby="home-services">
        <h2 className={groupHeading} id="home-services">Services</h2>
        {data ? services.length ? <ul ref={list} className="rows m-0 list-none p-0">
          {services.map((service) => <ServiceRow key={service.name} service={service} retry={retry} />)}
        </ul> : <p className="list-note m-0 px-4 py-3 text-muted">no services yet.</p>
          : !error && <>
            <p className="sr-only" role="status">loading home…</p>
            <div className="[&>div:nth-child(odd)]:bg-stripe [&>div]:flex [&>div]:h-[54px] [&>div]:items-center [&>div]:px-4" aria-hidden="true">
              {Array.from({ length: 7 }, (_, i) => <div key={i}><span className="h-2 w-24 bg-line-strong" /></div>)}
            </div>
          </>}
      </section>
    </main>
  )
}
