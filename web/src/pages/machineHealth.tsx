import { useEffect, useId, useRef, useState } from 'react'
import { Dialog, openDialog } from '../Dialog'
import { size } from '../size'
import { Ago, Time } from '../Time'
import { buttonStyle, Button, focusLanding, Glyph, PageHeader, PageState, StateMessage } from '../ui'
import { type Machine, type NamedPath, useMachineHealth } from './machineHealthQuery'

const title = 'Machine health'
const day = 86_400_000
const percentage = new Intl.NumberFormat(undefined, { style: 'percent', maximumFractionDigits: 1 })
const count = (n: number, noun: string) => `${n} ${noun}${n === 1 ? '' : 's'}`
const unavailable = new Set(['disk unavailable', 'sync result unavailable', 'battery unavailable'])
const stateRank: Record<Machine['state'], number> = { critical: 0, warning: 1, stale: 2, checking: 3, healthy: 4, retired: 5 }

function Trend({ history }: { history: Machine['history'] }) {
  const id = useId()
  const now = history.at(-1)
  if (!now) return <p className="m-0 font-mono text-[12px]/[18px] text-muted">no disk history in the last 90 days</p>
  const low = Math.min(...history.map((point) => point.disk_free_bytes))
  const high = Math.max(...history.map((point) => point.disk_free_bytes))
  const end = Date.parse(now.observed_at)
  // Use elapsed days, not sample indexes: missed reports should not compress the time between readings.
  const points = history.map((point) => [
    2 + 236 * (1 - Math.min(90, (end - Date.parse(point.observed_at)) / day) / 90),
    high === low ? 22 : 38 - 34 * (point.disk_free_bytes - low) / (high - low),
  ])
  return <figure className="m-0">
    <svg className="mb-1.5 block h-[42px] w-full text-fg" viewBox="0 0 240 42" preserveAspectRatio="none" role="img" aria-labelledby={id}>
      <path d="M2 40H238" className="fill-none stroke-line-strong" />
      {points.length > 1 && <polyline className="fill-none stroke-current stroke-[1.5] [vector-effect:non-scaling-stroke]" points={points.map((point) => point.join(',')).join(' ')} />}
      <circle className="fill-current" cx={points.at(-1)![0]} cy={points.at(-1)![1]} r="2" />
    </svg>
    <figcaption id={id} className="m-0 font-mono text-[12px]/[18px] text-muted">90-day history · lowest {size(low)} · latest {size(now.disk_free_bytes)}</figcaption>
  </figure>
}

function Largest({ label, paths }: { label: string; paths: NamedPath[] }) {
  return paths.length > 0 && <div className="[&+div]:mt-2.5">
    <h4 className="mx-0 mt-0 mb-1 font-mono text-[12px]/[18px] text-muted">{label}</h4>
    <ul className="m-0 list-none p-0">{paths.slice(0, 5).map(({ path, bytes }) => <li key={path} className="flex min-h-[47px] items-center justify-between gap-3 px-3 py-2 odd:bg-canvas"><code className="min-w-0 text-[12px]/[18px]">{path}</code><span className="shrink-0 font-mono text-[12px]/[18px] text-muted">{size(bytes)}</span></li>)}</ul>
  </div>
}

function uptime(seconds: number) {
  const hours = Math.floor(seconds / 3600)
  return hours >= 24 ? `${Math.floor(hours / 24)} d ${hours % 24} h` : hours ? `${hours} h` : `${Math.floor(seconds / 60)} min`
}

function MachineCard({ machine, locked, onRetire, onRestore }: {
  machine: Machine; locked: boolean; onRetire: () => void; onRestore: () => void
}) {
  const id = useId()
  const { latest, history, warnings, state } = machine
  const retired = state === 'retired'
  const lastKnown = retired || state === 'stale' || state === 'checking' || warnings.includes('stale')
  const reasons = warnings.filter((reason) => reason !== 'stale' && !unavailable.has(reason))
  const { disk, sync, scratch, worktrees, system, battery } = latest ?? {}

  return <article className="min-w-0 wrap-anywhere tabular-nums odd:bg-stripe [&>section]:px-4" aria-labelledby={id}>
    <header className="bg-toolbar px-4 py-3">
      <div className="mb-1 flex items-baseline justify-between gap-3"><h2 className="m-0 min-w-0 font-sans text-[16px]/[22px] font-normal" id={id}>{machine.name}</h2><span className="shrink-0 font-mono text-[12px]/[18px] text-muted data-[state=healthy]:text-added data-[state=critical]:text-deleted data-[state=warning]:text-warning" data-state={state}>{state}</span></div>
      <p className="m-0 font-mono text-[12px]/[18px] text-muted">reported <Ago iso={machine.last_report_at} />{lastKnown && <> · last known</>}</p>
      {lastKnown && <p className="m-0 font-mono text-[12px]/[18px] text-muted">last received <Time iso={machine.last_report_at} /></p>}
      {latest && latest.observed_at !== machine.last_report_at && <p className="m-0 font-mono text-[12px]/[18px] text-muted">measured <Ago iso={latest.observed_at} /></p>}
      {reasons.length > 0 && <p className={`mt-2.5 mx-0 mb-0 font-mono text-[12px]/[18px] ${state === 'critical' ? 'text-deleted' : 'text-warning'}`}>{reasons.join(' · ')}</p>}
      {state === 'critical' && <p className="mt-1.5 mx-0 mb-0">free space until at least 25 GB and 10% are available; the next full <code>nm-sync</code> run refreshes this report.</p>}
    </header>
    <section className="mt-4">
      <h3 className="mx-0 mt-0 mb-2 font-mono text-[12px]/[18px] text-muted">disk</h3>
      {disk ? <p className="m-0 flex flex-wrap items-baseline gap-x-2.5 gap-y-0.5 text-muted"><strong className="font-mono text-[26px]/[32px] font-normal tracking-[-.02em] text-fg">{size(disk.free_bytes)}</strong><span className="font-mono text-[12px]/[18px]">free of {size(disk.total_bytes)} · {percentage.format(disk.free_bytes / disk.total_bytes)} free</span></p>
        : <p className="m-0 font-mono text-[12px]/[18px] text-muted">disk unavailable</p>}
    </section>
    <details className="group mt-2">
      <summary className="flex min-h-row cursor-pointer list-none items-center gap-2 font-mono text-[12px]/[18px] text-muted [&::-webkit-details-marker]:hidden">
        <span className="shrink-0 group-open:rotate-90"><Glyph name="chevron" /></span>
        history, cleanup, and system details
      </summary>
      <Trend history={history} />
      <section className="mt-4">
        <h3 className="mx-0 mt-0 mb-2 font-mono text-[12px]/[18px] text-muted">cleanup</h3>
        <dl className="m-0 grid grid-cols-[minmax(0,2fr)_minmax(0,3fr)] gap-x-3 gap-y-1.5 font-mono text-[12px]/[18px] [&>dd]:text-right">
          <dt>scratch</dt><dd>{scratch ? size(scratch.bytes) : 'unavailable'}</dd>
          <dt>worktrees</dt><dd>{worktrees ? `${size(worktrees.bytes)} · ${count(worktrees.count, 'worktree')}` : 'unavailable'}</dd>
        </dl>
        {sync ? <>
          <p className="mt-3 mx-0 mb-1.5 font-mono text-[12px]/[18px] text-muted"><strong className={`font-normal ${sync.ok ? 'text-fg' : 'text-deleted'}`}>last full sync: {sync.ok ? 'succeeded' : 'failed'}</strong>{' · '}<Ago iso={sync.finished_at} />
            {sync.failed_count > 0 && <> · {count(sync.failed_count, 'failure')}</>}</p>
          <dl className="m-0 grid grid-cols-[minmax(0,2fr)_minmax(0,3fr)] gap-x-3 gap-y-1.5 font-mono text-[12px]/[18px] [&>dd]:text-right">
            <dt>uploaded</dt><dd>{size(sync.uploaded_bytes)}</dd>
            <dt>scratch freed</dt><dd>{size(sync.freed_bytes)}</dd>
            <dt>worktrees removed</dt><dd>{sync.worktrees_removed} · {size(sync.worktrees_freed_bytes)} freed</dd>
          </dl>
        </> : <p className="mt-2.5 mx-0 mb-0 font-mono text-[12px]/[18px] text-muted">sync result unavailable</p>}
        {latest?.path_detail === 'aggregate' ? <p className="mt-3 mx-0 mb-0 font-mono text-[12px]/[18px] text-muted">path names hidden on this machine</p>
          : !!(scratch?.largest.length || worktrees?.largest.length) && <div className="mt-3.5 mx-0 mb-0">
            <h3 className="mx-0 mt-0 mb-2 font-mono text-[12px]/[18px] text-muted">largest paths</h3>
            <Largest label="scratch" paths={scratch?.largest ?? []} />
            <Largest label="worktrees" paths={worktrees?.largest ?? []} />
          </div>}
      </section>
      <section className="mt-4">
        <h3 className="mx-0 mt-0 mb-2 font-mono text-[12px]/[18px] text-muted">system</h3>
        <dl className="m-0 grid grid-cols-[minmax(0,2fr)_minmax(0,3fr)] gap-x-3 gap-y-1.5 font-mono text-[12px]/[18px] [&>dd]:text-right">
          <dt>os</dt><dd>{system ? `${system.os} ${system.os_version}` : 'unavailable'}</dd>
          <dt>uptime</dt><dd>{system ? uptime(system.uptime_seconds) : 'unavailable'}</dd>
          {battery && <><dt>battery</dt><dd>{battery.maximum_capacity_percent}% capacity · {count(battery.cycle_count, 'cycle')} · {battery.condition.replaceAll('_', ' ')}</dd></>}
        </dl>
        {!battery && <p className="mt-1.5 mx-0 mb-0 font-mono text-[12px]/[18px] text-muted">battery unavailable</p>}
      </section>
    </details>
    <footer className="mt-4 flex justify-end px-4 pb-3"><Button className={`ghost -mr-[10px]${retired ? '' : ' [@media(max-width:700px)]:min-h-target-coarse'}`} busy={locked || machine.state === 'checking'} onClick={(event) => {
      if (retired) { event.currentTarget.focus({ preventScroll: true }); onRestore() }
      else openDialog(event, onRetire)
    }}>{retired ? 'restore' : 'retire machine'}</Button></footer>
  </article>
}

function RefreshAge({ at }: { at: number }) {
  const [, tick] = useState(0)
  useEffect(() => {
    const timer = setInterval(() => tick((n) => n + 1), 60_000)
    return () => clearInterval(timer)
  }, [at])
  return <span className="m-0 font-mono text-[12px]/[18px] text-muted">last refreshed <Ago iso={new Date(at).toISOString()} /></span>
}

export function Component() {
  const { snapshot, machines, change, pending, notice } = useMachineHealth()
  const [showRetired, setShowRetired] = useState(false)
  const [confirm, setConfirm] = useState<Machine>()
  const refresh = useRef<HTMLButtonElement>(null)
  const reload = () => { void snapshot.refetch({ cancelRefetch: false }) }
  if (!machines) return <PageState title={title} role={snapshot.isError ? 'alert' : undefined}
    message={snapshot.isError ? 'cannot load machine health. check the connection and retry.' : snapshot.isPaused ? 'waiting for a connection…' : 'loading machine health…'}
    action={snapshot.isError && <Button onClick={reload}>retry</Button>} />

  const active = machines.filter(({ state }) => state !== 'retired')
  const retired = machines.filter(({ state }) => state === 'retired')
  const warnings = active.filter(({ state }) => state === 'warning' || state === 'critical' || state === 'stale').length
  const checking = active.some(({ state }) => state === 'checking')
  const incomplete = active.some(({ warnings }) => warnings.some((warning) => warning !== 'battery unavailable' && unavailable.has(warning)))
  const summary = !active.length ? 'no active machines' : `${count(active.length, 'machine')} · ${warnings ? count(warnings, 'warning') :
    checking ? 'checking report' : incomplete ? 'no warnings · some data unavailable' : 'all clear'}`
  const visible = [...(showRetired ? machines : active)].sort((a, b) => stateRank[a.state] - stateRank[b.state])

  return <main className="mx-auto box-border w-full max-w-data px-12 pt-[76px] pb-12 max-[900px]:px-5 max-[700px]:pt-[30px] max-[700px]:[&_button]:min-h-target-coarse max-[700px]:[&_button]:min-w-target-coarse">
    <title>{`${title} · neenmachine`}</title>
    <PageHeader title={title} description="Review disk space, cleanup, and system reports." action={
      <Button ref={refresh} className="primary" busy={snapshot.isFetching || !!pending} onClick={reload}>{snapshot.isFetching ? 'refreshing…' : 'refresh'}</Button>
    } />
    <div className="mt-[43px] max-[700px]:mt-[25px] [&>.page-state]:px-0">
      <div className="mb-2 flex min-h-[50px] flex-wrap items-center justify-between gap-x-4 gap-y-1 bg-toolbar px-4 py-1">
        <div><p className="mx-0 mt-0 mb-0.5 font-mono text-sm font-semibold" role="status">{summary}</p><RefreshAge at={snapshot.dataUpdatedAt} /></div>
        <Button className="ghost aria-pressed:bg-selected" aria-pressed={showRetired} onClick={() => setShowRetired(!showRetired)}>show retired</Button>
      </div>
      {snapshot.isError && <p role="alert" className="my-2 mx-0 font-mono text-[12px]/[18px] text-deleted">refresh failed. showing the last loaded reports. try refresh again.</p>}
      {snapshot.isPaused && <p role="status" className="m-0 font-mono text-[12px]/[18px] text-muted">waiting for a connection to refresh.</p>}
      {notice && <p role="alert" className="my-2 mx-0 font-mono text-[12px]/[18px] text-deleted">{notice}</p>}
      {!visible.length ? <StateMessage message={retired.length ? 'no active machines. use show retired to view or restore a retired machine.' : <>no reports yet. update the <code>nm-sync</code> client on a machine, then run <code>nm-sync run</code>. reports appear after its first full run.</>}
          action={!retired.length && <a data-primitive="" className={`${buttonStyle} button -ml-[10px] min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`} data-ui="button" href="/sync/cli" download="nm-sync">download nm-sync</a>} />
        : <div className="grid grid-cols-[repeat(auto-fit,minmax(min(100%,21rem),1fr))] items-start gap-4">{visible.map((machine) => <MachineCard key={machine.id} machine={machine} locked={!!pending}
          onRetire={() => setConfirm(machine)} onRestore={() => change({ id: machine.id, retired: false })} />)}</div>}
    </div>
    <Dialog open={!!confirm} onOpenChange={(open) => { if (!open) setConfirm(undefined) }} title="retire machine?" initialFocus="cancel"
      finalFocus={opener => opener ?? refresh.current ?? false}
      description={<>this hides <strong>{confirm?.name}</strong> from the default view and stops its reports, but keeps history until it expires.
        use <code>nm-sync uninstall</code> on the machine first. you can restore it from “show retired”.</>}>
      {(cancel, complete) => <div className="actions flex flex-wrap items-center gap-1.5 dialog-actions mt-2.5">{cancel}
        <Button className="primary" onClick={() => {
          if (confirm) complete(() => {
            if (!showRetired && refresh.current) {
              focusLanding(refresh.current)
              refresh.current.scrollIntoView({ block: 'nearest' })
            }
            change({ id: confirm.id, retired: true })
          })
        }}>retire machine</Button>
      </div>}
    </Dialog>
  </main>
}
