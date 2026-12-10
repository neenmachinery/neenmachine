const gb = 1_000_000_000
const day = 86_400_000

export function healthFixture() {
  const clock = Date.now()
  const iso = (offset) => new Date(clock - offset).toISOString()
  function machine(id, name, state, warnings = [], free = 142, { aggregate, stale, failed, missing, desktop } = {}) {
    const age = stale ? 3 * day : id * 120_000
    const root = '~/.zeta/scratch/lanes/'
    const observed = iso(age + 60_000)
    const pointCount = 90 - Math.floor(age / day)
    return {
      id: id.toString(16).padStart(32, '0'), name, state, warnings, last_report_at: iso(age),
      retired_at: state === 'retired' ? iso(10_000) : null,
      latest: {
        observed_at: observed, path_detail: aggregate ? 'aggregate' : 'named',
        disk: missing ? null : { path: '/', total_bytes: 512 * gb, free_bytes: free * gb },
        system: { os: 'macOS', os_version: '26.1', uptime_seconds: 273600 },
        battery: desktop || missing ? null : { maximum_capacity_percent: 92, cycle_count: 85, condition: 'normal' },
        scratch: { path: '~/.zeta/scratch', bytes: 9.2 * gb, largest: aggregate ? [] : [
          { path: `${root}fixture-long-path-${'sample-'.repeat(9)}notes`, bytes: 5.7 * gb },
          { path: `${root}fixture-drafts`, bytes: 2.3 * gb },
        ] },
        worktrees: { path: '$ZETA_REPOS/.worktrees', bytes: 5.8 * gb, count: 4, largest: aggregate ? [] : [
          { path: '$REPO/.worktrees/fixture-layout', bytes: 3.1 * gb },
        ] },
        sync: missing ? null : { finished_at: observed, ok: !failed, failed_count: failed ? 2 : 0, uploaded_bytes: 760_000_000,
          freed_bytes: 2.4 * gb, worktrees_removed: 2, worktrees_freed_bytes: 800_000_000 },
      },
      history: missing ? [] : Array.from({ length: pointCount }, (_, index) => ({ observed_at: iso(age + 60_000 + (pointCount - 1 - index) * day),
        disk_total_bytes: 512 * gb, disk_free_bytes: (index === pointCount - 1 ? free : free + 5 + Math.round(4 * Math.sin(index / 8) + 2 * Math.sin(index / 2.7) + (index % 3)) - (index > 51 ? 8 : 0)) * gb })),
    }
  }
  return [
    machine(1, 'fixture desktop', 'healthy', ['battery unavailable'], 142, { desktop: true }),
    machine(2, 'fixture low disk', 'warning', ['low disk'], 42, { aggregate: true }),
    machine(3, 'fixture critical disk', 'critical', ['critical disk', 'sync failed', 'stale'], 8, { failed: true, stale: true }),
    machine(4, 'fixture failed sync', 'warning', ['sync failed'], 98, { failed: true }),
    machine(5, 'fixture missing data', 'healthy', ['disk unavailable', 'sync result unavailable', 'battery unavailable'], 0, { missing: true }),
    machine(6, 'fixture retired', 'retired'),
    machine(7, 'fixture stale', 'warning', ['low disk', 'stale'], 31, { stale: true }),
  ]
}
