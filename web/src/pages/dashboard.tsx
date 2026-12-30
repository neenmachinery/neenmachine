import { useQuery } from '@tanstack/react-query'
import { Link } from 'react-router'
import { ListDetail } from '../ListDetail'
import { Ago, date, Time } from '../Time'
import { size } from '../size'
import { buttonStyle, Button, PageHeader, Glyph, Facts, Meter, Note, StatGrid, StatusBadge, focusStyle } from '../ui'
import { dashboardQuery, type Job, type Service, type Storage } from './dashboardQuery'

const failed = (job: Job) => job.last_run_at !== null && job.status !== 'ok'

// "in 4 min", "in 3 h", then the date; the full time is on hover.
function Until({ iso }: { iso: string }) {
  const minutes = Math.ceil((new Date(iso).getTime() - Date.now()) / 60_000)
  const hours = Math.round(minutes / 60)
  const text = minutes < 1 ? 'now' : minutes < 60 ? `in ${minutes} min` : hours < 24 ? `in ${hours} h` : date.format(new Date(iso))
  return <time dateTime={iso} title={date.format(new Date(iso))}>{text}</time>
}

function ServiceStatus({ state }: { state: string }) {
  return <StatusBadge tone={state === 'down' ? 'bad' : state === 'up' ? 'good' : 'neutral'}>{state}</StatusBadge>
}

// The row's last-run cell: a failed job wins; otherwise the most recent run of any job.
function LastRun({ schedule }: { schedule: Job[] }) {
  const cell = 'cell min-w-0 text-left font-sans text-2xs text-muted tabular-nums'
  if (schedule.length === 0) return null
  const bad = schedule.find(failed)
  if (bad) return <span className={cell}><Link className="run-issues relative inline-block pointer-events-auto align-middle box-border min-h-target-pointer min-w-target-pointer [@media(max-width:700px),(any-pointer:coarse)]:min-h-target-coarse max-w-[min(100%,20vw)] px-[3px] py-0 m-0 border-0 bg-transparent [font:inherit] leading-[18px] content-center overflow-hidden text-ellipsis text-danger underline decoration-current underline-offset-[.2em] cursor-pointer touch-manipulation focus-visible:outline-offset-[-2px]" to="/activity?kind=operational"
    aria-label={`${bad.name} ${bad.status} — view operational issues`}>{bad.name} {bad.status}</Link></span>
  const runs = schedule.flatMap(({ last_run_at }) => (last_run_at ? [last_run_at] : []))
    .sort((a, b) => Date.parse(a) - Date.parse(b))
  if (runs.length) return <span className={cell}>ran <Ago iso={runs[runs.length - 1]} /></span>
  return <span className={cell}>{schedule.some(({ status }) => status === 'unreadable') ? 'history unreadable' : 'not run yet'}</span>
}

function NextRun({ schedule }: { schedule: Job[] }) {
  const next = schedule.flatMap(({ next_run_at }) => (next_run_at ? [next_run_at] : []))
    .sort((a, b) => Date.parse(a) - Date.parse(b))[0]
  return next && <span className="text-muted [@container(max-width:600px)]:hidden">next <Until iso={next} /></span>
}

function JobFacts({ job }: { job: Job }) {
  return (
    <section>
      <h3 className="mt-6 mb-0 mx-0 font-sans text-2xs text-muted">{job.name}</h3>
      <Facts className="mt-2! mb-4!" rows={[
        ['cron', <code>{job.cron}</code>],
        ['last run', job.last_run_at ? <><Time iso={job.last_run_at} /><span className={failed(job) ? 'text-danger' : 'text-muted'}> · {job.status}</span></>
          : <span className="text-muted">{job.status === 'unreadable' ? 'history unreadable' : 'not run yet'}</span>],
        ['next run', job.next_run_at ? <Time iso={job.next_run_at} /> : null],
      ]} />
    </section>
  )
}

function ServicePanel({ service, revision }: { service: Service | undefined; revision: string }) {
  if (!service) return <p className="text-muted">this service is no longer in the manifest list.</p>
  const { name, route, health, schedule } = service
  return (
    <div>
      <h2>{name}</h2>
      <Facts className="my-4!" rows={[
        ['health', <><ServiceStatus state={health.state} />{health.state !== 'down' && health.latency_ms != null &&
          <span className="text-muted"> · answered in {health.latency_ms} ms</span>}</>],
        ['route', <code>{route}</code>],
        ['deployed', name === 'dashboard' && revision ? <code>{revision}</code> : null],
      ]} />
      {health.state === 'down' && health.detail && <Note tone="danger" label="service down">{health.detail}</Note>}
      {schedule.length ? schedule.map((job) => <JobFacts key={job.name} job={job} />) : <p className="text-muted">no scheduled jobs.</p>}
      <Link data-primitive="" data-ui="button" className={`${buttonStyle} button -ml-[10px] mt-5 min-h-target-pointer min-w-target-pointer [@media(max-width:700px),(any-pointer:coarse)]:min-h-target-coarse [@media(max-width:700px),(any-pointer:coarse)]:min-w-target-coarse`} to={route} viewTransition>open {route}</Link>
    </div>
  )
}

const serviceGlyph: Record<string, string> = { activity: 'audio', agent: 'terminal', artifacts: 'folder', board: 'table', dashboard: 'terminal', documents: 'file', media: 'video', relay: 'open-page', tasks: 'done' }

const groupHeading = 'm-0 flex h-[48px] items-center bg-toolbar px-[16px] font-sans text-sm font-semibold'

const workDestinations = [
  { path: '/tasks', name: 'Tasks', detail: 'Track tickets and project notes.', glyph: 'done' },
  { path: '/artifacts', name: 'Artifacts', detail: 'Find files and manage uploads.', glyph: 'folder' },
  { path: '/documents', name: 'Documents', detail: 'Review the vault and tax records.', glyph: 'file' },
  { path: '/pages', name: 'Pages', detail: 'Read and publish pages.', glyph: 'open-page' },
  { path: '/board', name: 'Boards', detail: 'Open a shared canvas.', glyph: 'table' },
  { path: '/agent', name: 'Agent', detail: 'Continue a conversation.', glyph: 'terminal' },
] as const

// One volume reads as one value; separate devices get a label each.
export function storageVolumes({ data, artifacts, shared }: Storage) {
  return shared ? [['Shared volume', data]] as const : [['Data', data], ['Artifacts', artifacts]] as const
}

export function Component() {
  const { data, error, isFetching, isPaused, refetch } = useQuery({ ...dashboardQuery, refetchInterval: 30_000 })
  const refresh = <Button className="primary px-[14px] [@media(max-width:700px)]:min-h-target-coarse" onClick={() => void refetch({ cancelRefetch: false })} busy={isFetching} disabled={isPaused}>
    <svg className="shrink-0" viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" aria-hidden="true"><path d="M14 7a6 6 0 1 0-.6 4M14 2v5H9" /></svg>
    {isPaused ? 'Offline' : isFetching ? 'Checking…' : error ? 'Retry' : 'Refresh'}
  </Button>
  const services = data?.services ?? []
  const down = services.filter(({ health }) => health.state === 'down').length
  const up = services.filter(({ health }) => health.state === 'up').length
  const summary = data ? <span className="home-summary">
    {down > 0 && <><strong className="font-medium text-danger">{down} down</strong> · </>}{up} of {services.length} services up
  </span> : 'Check service health and storage.'

  return (
    <main className="home mx-auto box-border flex h-full w-full max-w-data flex-col px-[48px] pt-6 pb-8 max-[900px]:px-[20px] max-[700px]:pt-3">
      <title>home · neenmachine</title>
      <PageHeader title="Home" description={summary} action={refresh} />
      {isPaused ? <p className="list-note my-2 text-muted" role="status">{data ? 'offline. showing the last check.' : 'offline. waiting for the connection.'}</p>
        : error && <p className="list-note my-2 text-danger" role="alert">{error.message}{data && ' showing the last check.'}</p>}
      <section className="mt-5" aria-labelledby="home-work">
        <div className="mb-2 flex flex-wrap items-baseline justify-between gap-2">
          <h2 id="home-work" className="m-0 font-sans text-sm font-semibold">Start working</h2>
          <span className="font-sans text-xs text-muted">Your main spaces</span>
        </div>
        <div className="grid grid-cols-2 gap-2 min-[1100px]:grid-cols-3">
          {workDestinations.map(({ path, name, detail, glyph }) => {
            const unavailable = services.find(service => service.route === path)?.health.state === 'down'
            return <Link key={path} to={path} viewTransition data-primitive="" data-ui="list-row"
              className={`${focusStyle} relative box-border flex min-h-[76px] min-w-0 flex-col gap-1.5 border border-line-control bg-stripe px-3 py-2 text-fg no-underline hover:bg-hover pointer-coarse:min-h-target-coarse max-[520px]:min-h-[58px] ${unavailable ? 'max-[520px]:justify-start' : 'max-[520px]:justify-center'}`}>
              <span className="flex min-w-0 flex-wrap items-center gap-2 font-sans text-base font-semibold max-[520px]:text-sm"><Glyph name={glyph} />{name}
                {unavailable && <span className="ml-auto shrink-0 whitespace-nowrap max-[520px]:absolute max-[520px]:right-2 max-[520px]:bottom-1"><StatusBadge tone="bad">down</StatusBadge></span>}
              </span>
              <span className="text-xs text-muted max-[520px]:hidden">{detail}</span>
            </Link>
          })}
        </div>
      </section>
      <div className="mt-2 grid min-h-0 grid-cols-[minmax(0,1fr)_226px] items-start gap-[28px] max-[900px]:grid-cols-1 [@media(max-width:700px)]:mt-1 [&>.list-detail.open]:col-span-full [&>.list-detail]:max-h-full [&>.list-detail>.list-column]:max-h-full [&>.list-detail>.list-column]:overflow-auto
        [&_.rows>.row]:min-h-[54px] [&_.rows>.row:nth-child(odd):not([data-current])]:bg-stripe [@media(hover:hover)_and_(pointer:fine)]:[&_.rows>.row:not([data-current]):hover]:bg-hover [&_.rows>.row]:grid-cols-[minmax(0,1fr)_minmax(5rem,6rem)] [&_.rows>.row:has(.run-issues)]:grid-cols-[minmax(0,1fr)_auto_minmax(3rem,6rem)] [&_.rows>.row>a[data-id]]:min-h-[54px] [&_.rows>.row>a[data-id]]:min-w-0 [&_.rows>.row>a[data-id]]:px-[16px]">
        {data ? <ListDetail
          items={services.map((service) => ({ ...service, id: service.name }))}
          renderGroupHeader={() => <h2 className={groupHeading}>Services</h2>}
          title={({ name, route, schedule }) => <span className="grid w-full min-w-0 grid-cols-[minmax(0,1.2fr)_minmax(0,1fr)] items-center gap-x-3 gap-y-1 font-sans text-sm [@container(max-width:400px)]:grid-cols-1">
            <span className="row-title inline-flex min-w-0 items-center gap-3 font-semibold wrap-anywhere"><Glyph name={serviceGlyph[name] ?? 'terminal'} />{name}</span>
            <span className="text-2xs text-muted wrap-anywhere [@container(max-width:400px)]:pl-7">{route}</span>
            {schedule.length > 0 && !schedule.some(failed) && <span className="col-span-full pl-7 text-2xs"><LastRun schedule={schedule} /> <NextRun schedule={schedule} /></span>}
          </span>}
          meta={({ schedule, health }) => <>
            {schedule.some(failed) && <span className="flex flex-wrap items-center gap-x-2 font-sans text-2xs"><LastRun schedule={schedule} /><NextRun schedule={schedule} /></span>}
            <span><ServiceStatus state={health.state} /></span>
          </>}
          href={({ route }) => route}
          panel={(_, service) => <ServicePanel service={service} revision={data.revision} />}>
          {!services.length && <p className="list-note m-0 px-4 py-3 text-muted">no services yet. add one under <code>services/&lt;name&gt;/service.toml</code>.</p>}
        </ListDetail> : <section>
          <h2 className={groupHeading}>Services</h2>
          {!error && <p className="sr-only" role="status">loading home…</p>}
          {!error && <div className="[&>div:nth-child(odd)]:bg-stripe [&>div]:flex [&>div]:h-[54px] [&>div]:items-center [&>div]:px-4" aria-hidden="true">
            {Array.from({ length: 7 }, (_, i) => <div key={i}><span className="h-2 w-24 bg-line-strong" /></div>)}
          </div>}
        </section>}
        <section aria-labelledby="home-storage">
          <h2 className={groupHeading} id="home-storage">Storage</h2>
          {data && <>
            {data.storage.data || data.storage.artifacts ? <div className="mt-3"><StatGrid rows={storageVolumes(data.storage).map(([label, disk]) => [label, disk ? <>
              {size(disk.free)} <span className="text-2xs text-muted">free</span>
              <span className="block pb-2 text-2xs text-muted">{size(disk.total)} total</span>
              <Meter label={`${label} used`} value={disk.total - disk.free} max={disk.total} />
            </> : <span className="text-sm text-muted">unavailable</span>])} /></div>
              : <p className="m-0 px-4 pt-3 text-sm text-muted">storage unavailable</p>}
            <p className="mb-0 mt-3 px-4 text-2xs text-muted">Snapshot: {data.checked_at ? <Time iso={data.checked_at} /> : 'unavailable'}</p>
          </>}
        </section>
      </div>
    </main>
  )
}
