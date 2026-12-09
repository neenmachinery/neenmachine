import { useEffect, useId, useRef, useState } from 'react'
import { UnknownWrite } from '../api'
import { Dialog, openDialog } from '../Dialog'
import { size } from '../size'
import { Ago, Time } from '../Time'
import { Button, focusLanding, PageHeader, PageState, StateMessage } from '../ui'
import { type Machine, type NamedPath, useMachineHealth } from './machineHealthQuery'

const title = 'machine health'
const day = 86_400_000
const percentage = new Intl.NumberFormat(undefined, { style: 'percent', maximumFractionDigits: 1 })
const count = (n: number, noun: string) => `${n} ${noun}${n === 1 ? '' : 's'}`
const unavailable = new Set(['disk unavailable', 'sync result unavailable', 'battery unavailable'])

function Trend({ history }: { history: Machine['history'] }) {
  const id = useId()
  const now = history.at(-1)
  if (!now) return <p className="health-meta">no disk history in the last 90 days</p>
  const low = Math.min(...history.map((point) => point.disk_free_bytes))
  const high = Math.max(...history.map((point) => point.disk_free_bytes))
  const end = Date.parse(now.observed_at)
  // Use elapsed days, not sample indexes: missed reports should not compress the time between readings.
  const points = history.map((point) => [
    2 + 236 * (1 - Math.min(90, (end - Date.parse(point.observed_at)) / day) / 90),
    high === low ? 22 : 38 - 34 * (point.disk_free_bytes - low) / (high - low),
  ])
  return <figure className="health-trend">
    <svg viewBox="0 0 240 42" preserveAspectRatio="none" role="img" aria-labelledby={id}>
      <path d="M2 40H238" className="health-trend-base" />
      {points.length > 1 && <polyline points={points.map((point) => point.join(',')).join(' ')} />}
      <circle cx={points.at(-1)![0]} cy={points.at(-1)![1]} r="2" />
    </svg>
    <figcaption id={id} className="health-meta">90-day history · lowest {size(low)} · latest {size(now.disk_free_bytes)}</figcaption>
  </figure>
}

function Largest({ label, paths }: { label: string; paths: NamedPath[] }) {
  return paths.length > 0 && <div className="health-paths">
    <h4>{label}</h4>
    <ul>{paths.slice(0, 5).map(({ path, bytes }) => <li key={path}><code>{path}</code><span>{size(bytes)}</span></li>)}</ul>
  </div>
}

function uptime(seconds: number) {
  const hours = Math.floor(seconds / 3600)
  return hours >= 24 ? `${Math.floor(hours / 24)} d ${hours % 24} h` : hours ? `${hours} h` : `${Math.floor(seconds / 60)} min`
}

function MachineCard({ machine, locked, onRetire, onRestore }: {
  machine: Machine; locked: boolean; onRetire: (opener: HTMLButtonElement) => void; onRestore: () => void
}) {
  const id = useId()
  const { latest, history, warnings } = machine
  const retired = machine.state === 'retired'
  const stale = machine.state === 'stale' || warnings.includes('stale')
  const lastKnown = retired || stale || machine.state === 'checking'
  const state = stale ? 'stale' : machine.state
  const reasons = warnings.filter((reason) => reason !== 'stale' && !unavailable.has(reason))
  const { disk, sync, scratch, worktrees, system, battery } = latest ?? {}

  return <article className="health-machine" aria-labelledby={id}>
    <header>
      <div className="health-machine-title"><h2 id={id}>{machine.name}</h2><span className="health-state" data-state={state}>{state}</span></div>
      <p className="health-meta">reported <Ago iso={machine.last_report_at} />{lastKnown && <> · last known</>}</p>
      {lastKnown && <p className="health-meta">last received <Time iso={machine.last_report_at} /></p>}
      {latest && latest.observed_at !== machine.last_report_at && <p className="health-meta">measured <Ago iso={latest.observed_at} /></p>}
      {reasons.length > 0 && <p className="health-reasons">{reasons.join(' · ')}</p>}
    </header>
    <section>
      <h3>disk</h3>
      {disk ? <p className="health-disk"><strong>{size(disk.free_bytes)}</strong><span>free of {size(disk.total_bytes)} · {percentage.format(disk.free_bytes / disk.total_bytes)} free</span></p>
        : <p className="health-meta">disk unavailable</p>}
      <Trend history={history} />
    </section>
    <section>
      <h3>cleanup</h3>
      <dl className="health-facts">
        <dt>scratch</dt><dd>{scratch ? size(scratch.bytes) : 'unavailable'}</dd>
        <dt>worktrees</dt><dd>{worktrees ? `${size(worktrees.bytes)} · ${count(worktrees.count, 'worktree')}` : 'unavailable'}</dd>
      </dl>
      {sync ? <>
        <p className="health-run"><strong>last full sync: {sync.ok ? 'succeeded' : 'failed'}</strong>{' · '}<Ago iso={sync.finished_at} />
          {sync.failed_count > 0 && <> · {count(sync.failed_count, 'failure')}</>}</p>
        <dl className="health-facts">
          <dt>uploaded</dt><dd>{size(sync.uploaded_bytes)}</dd>
          <dt>scratch freed</dt><dd>{size(sync.freed_bytes)}</dd>
          <dt>worktrees removed</dt><dd>{sync.worktrees_removed} · {size(sync.worktrees_freed_bytes)} freed</dd>
        </dl>
      </> : <p className="health-meta">sync result unavailable</p>}
      {latest?.path_detail === 'aggregate' ? <p className="health-meta health-private">path names hidden on this machine</p>
        : !!(scratch?.largest.length || worktrees?.largest.length) && <div className="health-largest">
          <h3>largest paths</h3>
          <Largest label="scratch" paths={scratch?.largest ?? []} />
          <Largest label="worktrees" paths={worktrees?.largest ?? []} />
        </div>}
    </section>
    <section className="health-system">
      <h3>system</h3>
      <dl className="health-facts">
        <dt>os</dt><dd>{system ? `${system.os} ${system.os_version}` : 'unavailable'}</dd>
        <dt>uptime</dt><dd>{system ? uptime(system.uptime_seconds) : 'unavailable'}</dd>
        {battery && <><dt>battery</dt><dd>{battery.maximum_capacity_percent}% capacity · {count(battery.cycle_count, 'cycle')} · {battery.condition.replaceAll('_', ' ')}</dd></>}
      </dl>
      {!battery && <p className="health-meta">battery unavailable</p>}
    </section>
    <footer><Button className="ghost" busy={locked || machine.state === 'checking'} onClick={(event) => {
      if (retired) { event.currentTarget.focus({ preventScroll: true }); onRestore() }
      else openDialog(event, () => onRetire(event.currentTarget))
    }}>{retired ? 'restore' : 'retire machine'}</Button></footer>
  </article>
}

function RefreshAge({ at }: { at: number }) {
  const [, tick] = useState(0)
  useEffect(() => {
    const timer = setInterval(() => tick((n) => n + 1), 60_000)
    return () => clearInterval(timer)
  }, [at])
  return <span className="health-meta">last refreshed <Ago iso={new Date(at).toISOString()} /></span>
}

export function Component() {
  const { snapshot, machines, change, pending } = useMachineHealth()
  const [showRetired, setShowRetired] = useState(false)
  const [confirm, setConfirm] = useState<Machine>()
  const refresh = useRef<HTMLButtonElement>(null)
  const opener = useRef<HTMLButtonElement>(null)
  const reload = () => { void snapshot.refetch({ cancelRefetch: false }) }
  if (!machines) return <PageState title={title} role={snapshot.isError ? 'alert' : undefined}
    message={snapshot.isError ? 'cannot load machine health. check the connection and retry.' : snapshot.isPaused ? 'waiting for a connection…' : 'loading machine health…'}
    action={snapshot.isError && <Button onClick={reload}>retry</Button>} />

  const active = machines.filter(({ state }) => state !== 'retired')
  const retired = machines.filter(({ state }) => state === 'retired')
  const warnings = active.filter(({ state, warnings }) => state === 'warning' || state === 'critical' || state === 'stale' || warnings.includes('stale')).length
  const checking = active.some(({ state }) => state === 'checking')
  const incomplete = active.some(({ warnings }) => warnings.some((warning) => warning !== 'battery unavailable' && unavailable.has(warning)))
  const summary = !active.length ? 'no active machines' : `${count(active.length, 'machine')} · ${warnings ? count(warnings, 'warning') :
    checking ? 'checking report' : incomplete ? 'no warnings · some data unavailable' : 'all clear'}`
  const visible = showRetired ? machines : active

  return <main className="page health">
    <title>{`${title} · neenmachine`}</title>
    <PageHeader title={title}>
      <Button ref={refresh} busy={snapshot.isFetching || !!pending} onClick={reload}>{snapshot.isFetching ? 'refreshing…' : 'refresh'}</Button>
    </PageHeader>
    <div className="health-body">
      <div className="health-overview">
        <div><p className="health-answer" role="status">{summary}</p><RefreshAge at={snapshot.dataUpdatedAt} /></div>
        <Button aria-pressed={showRetired} onClick={() => setShowRetired(!showRetired)}>show retired</Button>
      </div>
      {snapshot.isError && <p role="alert" className="health-reasons">refresh failed. showing the last loaded reports. try refresh again.</p>}
      {snapshot.isPaused && <p role="status" className="health-meta">waiting for a connection to refresh.</p>}
      {change.isError && <p role="alert" className="health-reasons">{!(change.error instanceof UnknownWrite) &&
        `could not ${change.variables?.retired ? 'retire' : 'restore'} machine. `}{change.error.message}</p>}
      {!visible.length ? <StateMessage message={retired.length ? 'no active machines. use show retired to view or restore a retired machine.' : <>no reports yet. update the <code>nm-sync</code> client on a machine, then run <code>nm-sync run</code>. reports appear after its first full run.</>}
          action={!retired.length && <a className="button" data-ui="button" href="/sync/cli" download="nm-sync">download nm-sync</a>} />
        : <div className="health-grid">{visible.map((machine) => <MachineCard key={machine.id} machine={machine} locked={!!pending}
          onRetire={(button) => { opener.current = button; setConfirm(machine) }} onRestore={() => change.mutate({ id: machine.id, retired: false })} />)}</div>}
    </div>
    <Dialog open={!!confirm} onOpenChange={(open) => { if (!open) setConfirm(undefined) }} title="retire machine?" initialFocus="cancel"
      finalFocus={() => opener.current?.isConnected ? opener.current : refresh.current ?? false}
      description={<>this hides <strong>{confirm?.name}</strong> from the default view and stops its reports, but keeps history until it expires.
        use <code>nm-sync uninstall</code> on the machine first. you can restore it from “show retired”.</>}>
      {(cancel, complete) => <div className="dialog-actions">{cancel}
        <Button className="primary" onClick={() => {
          if (confirm) complete(() => {
            if (!showRetired && refresh.current) {
              focusLanding(refresh.current)
              refresh.current.scrollIntoView({ block: 'nearest' })
            }
            change.mutate({ id: confirm.id, retired: true })
          })
        }}>retire machine</Button>
      </div>}
    </Dialog>
  </main>
}
