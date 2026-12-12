import { useQuery } from '@tanstack/react-query'
import { Link } from 'react-router'
import { ListDetail } from '../ListDetail'
import { Ago, date, Time } from '../Time'
import { size } from '../size'
import { buttonStyle, Button, PageHeader, Glyph, factsStyle } from '../ui'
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
  const [tone, shape] = state === 'up' ? ['text-muted', <circle cx="8" cy="8" r="3" fill="currentColor" />]
    : state === 'down' ? ['text-danger', <><circle cx="8" cy="8" r="6.25" fill="currentColor" /><path d="M6 6l4 4M10 6l-4 4" stroke="var(--color-canvas)" strokeWidth="1.5" strokeLinecap="round" /></>]
    : ['text-muted', <circle cx="8" cy="8" r="5.5" fill="none" stroke="currentColor" strokeWidth="1.5" strokeDasharray="2.5 2" />]
  return <svg className={`shrink-0 ${tone}`} viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">{shape}</svg>
}

// The row's last-run cell: a failed job wins; otherwise the most recent run of any job.
function LastRun({ schedule }: { schedule: Job[] }) {
  const cell = 'cell min-w-0 text-left font-mono text-[12px]/[18px] text-muted tabular-nums'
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
      <h3 className="mt-6 mb-0 mx-0 font-mono text-[12px]/[18px] text-muted">{job.name}</h3>
      <dl className={`${factsStyle} [&&]:grid-cols-[5.5rem_minmax(0,1fr)] [&&]:mt-2 [&&]:mb-4`}>
        <div><dt>cron</dt><dd><code>{job.cron}</code></dd></div>
        <div><dt>last run</dt><dd>{job.last_run_at ? <><Time iso={job.last_run_at} /><span className={failed(job) ? 'text-danger' : 'text-muted'}> · {job.status}</span></>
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
        <div><dt>health</dt><dd>{health.state === 'down' ? <strong className="font-medium text-danger">down{health.detail && <>: {health.detail}</>}</strong>
          : <>{health.state}{health.latency_ms !== null && <span className="text-muted">, answered in {health.latency_ms} ms</span>}</>}</dd></div>
        <div><dt>route</dt><dd><code>{route}</code></dd></div>
        {name === 'dashboard' && revision && <div><dt>deployed</dt><dd><code>{revision}</code></dd></div>}
      </dl>
      {schedule.length ? schedule.map((job) => <JobFacts key={job.name} job={job} />) : <p className="text-muted">no scheduled jobs.</p>}
      <Link data-primitive="" data-ui="button" className={`${buttonStyle} button -ml-[10px] mt-5 min-h-target-pointer min-w-target-pointer [@media(max-width:700px),(any-pointer:coarse)]:min-h-target-coarse [@media(max-width:700px),(any-pointer:coarse)]:min-w-target-coarse`} to={route} viewTransition>open {route}</Link>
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

const serviceGlyph: Record<string, string> = { activity: 'audio', agent: 'terminal', artifacts: 'folder', board: 'table', dashboard: 'terminal', relay: 'open-page', tasks: 'done' }

const groupHeading = 'm-0 flex h-[48px] items-center bg-toolbar px-[16px] font-mono text-sm font-semibold'

function Volume({ label, disk }: { label: string; disk: Disk }) {
  return <div className="mx-4 mt-6">
    <dt className="text-sm font-semibold text-fg">{label}</dt>
    <dd className="mt-1.5 text-[13px] text-muted">{disk ? <>
      {size(disk.free)} free / {size(disk.total)}
      <div aria-hidden="true" className="mt-1 h-1 bg-line-strong"><div className="h-full bg-muted" style={{ width: `${disk.total > 0 ? Math.max(0, Math.min(100, (1 - disk.free / disk.total) * 100)) : 0}%` }} /></div>
    </> : 'unknown'}</dd>
  </div>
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
    <main className="home mx-auto box-border flex h-full w-full max-w-[1040px] flex-col px-[48px] pt-[76px] pb-8 max-[900px]:px-[20px] max-[700px]:pt-[30px]">
      <title>home · neenmachine</title>
      <PageHeader title="Home" description={summary} action={refresh} />
      {isPaused ? <p className="list-note my-2 text-muted" role="status">{data ? 'offline. showing the last check.' : 'offline. waiting for the connection.'}</p>
        : error && <p className="list-note my-2 text-danger" role="alert">{error.message}{data && ' showing the last check.'}</p>}
      <div className="mt-[43px] grid min-h-0 grid-cols-[minmax(0,1fr)_226px] items-start gap-[28px] max-[900px]:grid-cols-1 max-[700px]:mt-[25px] [&>.list-detail.open]:col-span-full [&>.list-detail]:max-h-full [&>.list-detail>.list-column]:max-h-full [&>.list-detail>.list-column]:overflow-auto
        [&_.rows>.row]:min-h-[54px] [&_.rows>.row:nth-child(odd):not([data-current])]:bg-stripe [@media(hover:hover)_and_(pointer:fine)]:[&_.rows>.row:not([data-current]):hover]:bg-hover [&_.rows>.row]:grid-cols-[minmax(0,1fr)_minmax(5rem,6rem)] [&_.rows>.row:has(.run-issues)]:grid-cols-[minmax(0,1fr)_auto_minmax(3rem,6rem)] [&_.rows>.row>a[data-id]]:min-h-[54px] [&_.rows>.row>a[data-id]]:min-w-0 [&_.rows>.row>a[data-id]]:px-[16px]">
        {data ? <ListDetail
          items={services.map((service) => ({ ...service, id: service.name }))}
          renderGroupHeader={() => <h2 className={groupHeading}>Services</h2>}
          title={({ name, route, schedule }) => <span className="grid w-full min-w-0 grid-cols-[minmax(0,1.2fr)_minmax(0,1fr)] items-center gap-x-3 gap-y-1 font-mono text-sm [@container(max-width:300px)]:grid-cols-1">
            <span className="row-title inline-flex min-w-0 items-center gap-3 font-semibold wrap-anywhere"><Glyph name={serviceGlyph[name] ?? 'terminal'} />{name}</span>
            <span className="text-xs text-muted wrap-anywhere">{route}</span>
            {schedule.length > 0 && !schedule.some(failed) && <span className="col-span-full pl-7 text-xs"><LastRun schedule={schedule} /> <NextRun schedule={schedule} /></span>}
          </span>}
          meta={({ schedule, health }) => <>
            {schedule.some(failed) && <span className="flex flex-wrap items-center gap-x-2 font-mono text-xs"><LastRun schedule={schedule} /><NextRun schedule={schedule} /></span>}
            <span className={`flex items-center gap-1 font-mono text-xs wrap-anywhere ${health.state === 'down' ? 'text-danger' : 'text-muted'}`}><StatusGlyph state={health.state} /><span className="capitalize">{health.state}</span></span>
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
        <section className="font-mono">
          <h2 className={groupHeading}>Storage</h2>
          {data && <>
            {data.storage.data || data.storage.artifacts ? <dl className="m-0">
              <Volume label={data.storage.shared ? 'Shared volume' : 'Data'} disk={data.storage.data} />
              {!data.storage.shared && <Volume label="Artifacts" disk={data.storage.artifacts} />}
            </dl> : <p className="mx-4 mt-6 text-sm text-muted">{storageText(data.storage)}</p>}
            <p className="mx-4 my-6 text-xs text-muted">Snapshot: <Time iso={data.checked_at} /></p>
          </>}
        </section>
      </div>
    </main>
  )
}
