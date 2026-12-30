import { useId, useRef, useState } from 'react'
import { Dialog, openDialog } from '../Dialog'
import { size } from '../size'
import { Ago, Time } from '../Time'
import { buttonStyle, Button, PageHeader, PageState, StateMessage, Meter, StatusBadge } from '../ui'
import { type Machine, type NamedPath, useMachineHealth } from './machineHealthQuery'

const title = 'Machine health'
const groupHeading = 'm-0 flex h-[48px] items-center bg-toolbar px-4 font-mono text-sm font-semibold'
const day = 86_400_000
const percentage = new Intl.NumberFormat(undefined, { style: 'percent', maximumFractionDigits: 1 })
const count = (n: number, noun: string) => `${n} ${noun}${n === 1 ? '' : 's'}`
const stateTone = { critical: 'bad', warning: 'warn', stale: 'neutral', checking: 'neutral', healthy: 'good', retired: 'neutral' } as const
const missing = (message: string) => <span className="text-muted">{message}</span>
const stateRank: Record<Machine['state'], number> = { critical: 0, warning: 1, stale: 2, checking: 3, healthy: 4, retired: 5 }

function Trend({ history }: { history: Machine['history'] }) {
  const id = useId()
  const now = history.at(-1)
  if (!now) return <p className="m-0 font-mono text-2xs text-muted">no disk history in the last 90 days</p>
  const low = Math.min(...history.map((point) => point.disk_free_bytes))
  const high = Math.max(...history.map((point) => point.disk_free_bytes))
  const end = Date.parse(now.observed_at)
  // Use elapsed days, not sample indexes: missed reports should not compress the time between readings.
  const points = history.map((point) => [
    2 + 236 * (1 - Math.min(90, (end - Date.parse(point.observed_at)) / day) / 90),
    high === low ? 22 : 38 - 34 * (point.disk_free_bytes - low) / (high - low),
  ])
  return <figure className="m-0">
    <svg className="mb-1.5 block h-[42px] w-full text-data-2" viewBox="0 0 240 42" preserveAspectRatio="none" role="img" aria-labelledby={id}>
      <path d="M2 40H238" className="fill-none stroke-line-strong" />
      {points.length > 1 && <polyline className="fill-none stroke-current stroke-[1.5] [vector-effect:non-scaling-stroke]" points={points.map((point) => point.join(',')).join(' ')} />}
      <circle className="fill-current" cx={points.at(-1)![0]} cy={points.at(-1)![1]} r="2" />
    </svg>
    <figcaption id={id} className="m-0 font-mono text-2xs text-muted">90-day history · lowest {size(low)} · latest {size(now.disk_free_bytes)}</figcaption>
  </figure>
}

function Largest({ label, paths }: { label: string; paths: NamedPath[] }) {
  return paths.length > 0 && <div className="mt-1 w-full min-w-0">
    <h4 className="mx-0 mt-0 mb-0.5 font-mono text-2xs font-normal text-muted">largest {label} paths</h4>
    <ul className="m-0 list-none p-0">{paths.slice(0, 5).map(({ path, bytes }) => <li key={path} className="flex items-baseline justify-between gap-3 py-0.5"><code className="min-w-0 text-2xs">{path}</code><span className="shrink-0 font-mono text-2xs text-muted">{size(bytes)}</span></li>)}</ul>
  </div>
}

function uptime(seconds: number) {
  const hours = Math.floor(seconds / 3600)
  return hours >= 24 ? `${Math.floor(hours / 24)} d ${hours % 24} h` : hours ? `${hours} h` : `${Math.floor(seconds / 60)} min`
}

// Disk free space, its 90-day trend, and, when it is low, the warning and how to clear it.
function Disk({ machine }: { machine: Machine }) {
  const { latest, warnings, state, history } = machine
  const disk = latest?.disk
  const low = warnings.filter((reason) => reason === 'low disk' || reason === 'critical disk')
  return <div className="min-w-0">
    {disk && disk.total_bytes > 0 ? <>
      <p className="m-0 font-mono text-sm">{size(disk.free_bytes)} <span className="text-2xs text-muted">free of {size(disk.total_bytes)} · {percentage.format(disk.free_bytes / disk.total_bytes)}</span></p>
      {/* Match the report's strict free-byte thresholds; Meter compares occupied bytes inclusively. */}
      <div className="mt-1.5 mb-2"><Meter label="disk used" value={disk.total_bytes - disk.free_bytes} max={disk.total_bytes}
        warn={disk.total_bytes - Math.ceil(Math.max(25 * 2 ** 30, disk.total_bytes / 10)) + 1}
        danger={disk.total_bytes - Math.ceil(Math.max(10 * 2 ** 30, disk.total_bytes / 20)) + 1} /></div>
    </> : <p className="m-0 mb-2 font-mono text-2xs">{missing('disk unavailable')}</p>}
    {low.length > 0 && <p className={`m-0 mb-2 font-mono text-2xs/[15px] ${state === 'critical' ? 'text-danger' : 'text-orange'}`}>{low.join(' · ')}</p>}
    {state === 'critical' && <p className="m-0 mb-2 font-mono text-2xs/[15px]">free space until at least 25 GB and 10% are available; the next full <code>nm-sync</code> run refreshes this report.</p>}
    <Trend history={history} />
  </div>
}

// Who the machine is, how fresh its report is, and its system facts.
function Identity({ machine, id }: { machine: Machine; id: string }) {
  const { latest, warnings, state } = machine
  const stale = state === 'stale' || warnings.includes('stale')
  const lastKnown = state === 'retired' || stale || state === 'checking'
  const { system, battery } = latest ?? {}
  const about = [
    system && `${system.os} ${system.os_version}`,
    system && `up ${uptime(system.uptime_seconds)}`,
    battery && `battery ${battery.maximum_capacity_percent}% · ${count(battery.cycle_count, 'cycle')} · ${battery.condition.replaceAll('_', ' ')}`,
  ].filter(Boolean).join(' · ')
  return <div className="min-w-0">
    <div className="flex items-baseline justify-between gap-3"><h3 className="m-0 min-w-0 font-mono text-sm font-semibold" id={id}>{machine.name}</h3><div className="shrink-0"><StatusBadge tone={stateTone[state]}>{state}</StatusBadge></div></div>
    <p className="m-0 mt-1 font-mono text-2xs text-muted">reported <Ago iso={machine.last_report_at} />{lastKnown && <> · last known</>}</p>
    {stale && <p className={`m-0 font-mono text-2xs/[15px] ${state === 'critical' ? 'text-danger' : 'text-orange'}`}>no report since <Time iso={machine.last_report_at} /></p>}
    {lastKnown && !stale && <p className="m-0 font-mono text-2xs text-muted">last received <Time iso={machine.last_report_at} /></p>}
    {latest && latest.observed_at !== machine.last_report_at && <p className="m-0 font-mono text-2xs text-muted">measured <Ago iso={latest.observed_at} /></p>}
    {about && <p className="m-0 mt-1 font-mono text-2xs text-muted">{about}</p>}
  </div>
}

// The last sync, what scratch and worktrees hold, and the retire or restore action.
function Cleanup({ machine, locked, notice, onRetire, onRestore }: MachineRowProps) {
  const { latest, state } = machine
  const retired = state === 'retired'
  const { sync, scratch, worktrees } = latest ?? {}
  return <div className="flex min-w-0 flex-col items-start gap-1 font-mono text-2xs/[15px]">
    {sync ? <>
      <p className="m-0">last full sync <strong className={`font-normal ${sync.ok ? 'text-fg' : 'text-danger'}`}>{sync.ok ? 'succeeded' : 'failed'}</strong>{' · '}<Ago iso={sync.finished_at} />
        {sync.failed_count > 0 && <span className="text-danger"> · {count(sync.failed_count, 'failure')}</span>}</p>
      <p className="m-0 text-muted">uploaded {size(sync.uploaded_bytes)} · freed {size(sync.freed_bytes)} · {count(sync.worktrees_removed, 'worktree')} removed ({size(sync.worktrees_freed_bytes)})</p>
    </> : <p className="m-0">{missing('sync result unavailable')}</p>}
    <p className="m-0 text-muted">scratch {scratch ? size(scratch.bytes) : 'unavailable'} · worktrees {worktrees ? `${size(worktrees.bytes)} · ${count(worktrees.count, 'worktree')}` : 'unavailable'}</p>
    {latest?.path_detail === 'aggregate' ? <p className="m-0 text-muted">path names hidden on this machine</p> : <>
      <Largest label="scratch" paths={scratch?.largest ?? []} />
      <Largest label="worktree" paths={worktrees?.largest ?? []} />
    </>}
    <Button className={`ghost mt-auto${retired ? '' : ' [@media(max-width:700px)]:min-h-target-coarse'}`} busy={locked || state === 'checking'} onClick={(event) => {
      if (retired) { event.currentTarget.focus({ preventScroll: true }); onRestore() }
      else openDialog(event, onRetire)
    }}>{retired ? 'restore' : 'retire machine'}</Button>
    {notice && <p role="alert" className="m-0 text-deleted">{notice}</p>}
  </div>
}

type MachineRowProps = { machine: Machine; locked: boolean; notice?: string; onRetire: () => void; onRestore: () => void }

function MachineRow(props: MachineRowProps) {
  const id = useId()
  return <article className="grid min-w-0 grid-cols-[minmax(0,1fr)_minmax(0,1.2fr)_minmax(0,1fr)] gap-x-6 gap-y-3 px-4 py-3 wrap-anywhere tabular-nums max-[900px]:grid-cols-1" aria-labelledby={id}>
    <Identity machine={props.machine} id={id} />
    <Disk machine={props.machine} />
    <Cleanup {...props} />
  </article>
}

export function Component() {
  const { snapshot, machines, change, pending, notice } = useMachineHealth()
  const [confirm, setConfirm] = useState<Machine>()
  const refresh = useRef<HTMLButtonElement>(null)
  const heading = useId()
  const reload = () => { void snapshot.refetch({ cancelRefetch: false }) }
  if (!machines) return <PageState title={title} role={snapshot.isError ? 'alert' : undefined}
    message={snapshot.isError ? 'cannot load machine health. check the connection and retry.' : snapshot.isPaused ? 'waiting for a connection…' : 'loading machine health…'}
    action={snapshot.isError && <Button onClick={reload}>retry</Button>} />

  // One sorted container for every report, so a retire or restore moves the same row (and its focused action)
  // between the active rows and the retired rows below them.
  const reports = [...machines].sort((a, b) => stateRank[a.state] - stateRank[b.state])
  const active = reports.filter(({ state }) => state !== 'retired')
  const rowNotice = notice && reports.some(({ id }) => id === notice.id)

  return <main className="mx-auto box-border w-full max-w-data px-12 pt-6 pb-12 max-[900px]:px-5 max-[700px]:pt-3 max-[700px]:[&_button]:min-h-target-coarse max-[700px]:[&_button]:min-w-target-coarse">
    <title>{`${title} · neenmachine`}</title>
    <PageHeader title={title} description={null} action={
      <Button ref={refresh} className="primary" busy={snapshot.isFetching || !!pending} onClick={reload}>{snapshot.isFetching ? 'refreshing…' : 'refresh'}</Button>
    } />
    <div className="mt-2 [@media(max-width:700px)]:mt-1 [&>.page-state]:px-0">
      {snapshot.isError && <p role="alert" className="my-2 mx-0 font-mono text-2xs text-deleted">refresh failed. showing the last loaded reports. try refresh again.</p>}
      {snapshot.isPaused && <p role="status" className="m-0 font-mono text-2xs text-muted">waiting for a connection to refresh.</p>}
      {notice && !rowNotice && <p role="alert" className="my-2 mx-0 font-mono text-2xs text-deleted">{notice.text}</p>}
      {!active.length && <StateMessage message={machines.length ? 'no active machines. restore a retired machine below.' : <>no reports yet. update the <code>nm-sync</code> client on a machine, then run <code>nm-sync run</code>. reports appear after its first full run.</>}
        action={!machines.length && <a data-primitive="" className={`${buttonStyle} button -ml-[10px] min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`} data-ui="button" href="/sync/cli" download="nm-sync">download nm-sync</a>} />}
      {/* The active rows sit under this heading and the retired rows under Retired, so the machine names are one level below. */}
      {machines.length > 0 && <h2 className="sr-only" id={heading}>Machines</h2>}
      {machines.length > 0 && <section className="machines [&>article:nth-of-type(odd)]:bg-stripe" aria-labelledby={heading}>
        {reports.flatMap((machine, index) => [
          ...index === active.length ? [<h2 key="retired" className={`${groupHeading} mt-6`}>Retired</h2>] : [],
          <MachineRow key={machine.id} machine={machine} locked={!!pending} notice={notice?.id === machine.id ? notice.text : undefined}
            onRetire={() => setConfirm(machine)} onRestore={() => change({ id: machine.id, retired: false })} />,
        ])}
      </section>}
    </div>
    <Dialog open={!!confirm} onOpenChange={(open) => { if (!open) setConfirm(undefined) }} title="retire machine?" initialFocus="cancel"
      finalFocus={opener => opener ?? refresh.current ?? false}
      description={<>this hides <strong>{confirm?.name}</strong> from the default view and stops its reports, but keeps history until it expires.
        use <code>nm-sync uninstall</code> on the machine first. you can restore it from the retired machines below.</>}>
      {(cancel, complete) => <div className="actions flex flex-wrap items-center gap-1.5 dialog-actions mt-2.5">{cancel}
        <Button className="primary" onClick={() => {
          if (confirm) complete(() => change({ id: confirm.id, retired: true }))
        }}>retire machine</Button>
      </div>}
    </Dialog>
  </main>
}
