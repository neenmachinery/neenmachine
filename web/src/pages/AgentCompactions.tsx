// NM-260 R1c: recent context compactions of the resident main-thread session (last 90 days, read-only).
import { useId, useRef, useState } from 'react'
import { Ago } from '../Time'
import { Button, focusLanding, StateMessage } from '../ui'
import { useRead } from './AgentHistory'
import { MainRefusal, type MemoryCompaction, type MemoryCompactions, readMemoryCompactions } from './agentMainApi'

const failure = (error: unknown, fallback: string) => error instanceof MainRefusal && error.code ? error.message : fallback
const shortSession = (id: string) => id.length > 8 ? id.slice(0, 8) : id
// An idle run that ends any other way than `committed` wrote nothing.
const outcomes = { floor_above_target: 'nothing written: floor above target', cancelled: 'nothing written: cancelled', stale: 'nothing written: stale' }
const formatTokens = (tokens: number | null) => tokens === null ? 'tokens unknown' : `${tokens.toLocaleString()} tokens`

function CompactionRow({ row }: { row: MemoryCompaction }) {
  return <li className="flex min-w-0 flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5 border-b border-line-soft px-gutter py-2 font-mono text-sm odd:bg-stripe">
    <span className="flex min-w-0 flex-wrap items-baseline gap-x-2.5 gap-y-0.5 tabular-nums">
      <span className="text-fg [&_time]:text-sm"><Ago iso={row.ended_at} /></span>
      <span className="text-muted">{formatTokens(row.token_count)}</span>
      {row.cause ? <span className="text-xs text-muted">{row.cause === 'idle' ? 'while idle' : 'requested'}</span>
        : row.turn !== null && <span className="text-xs text-muted">turn {row.turn}</span>}
      {row.outcome && row.outcome !== 'committed' && <span className="text-xs text-muted">{outcomes[row.outcome]}</span>}
    </span>
    <code title={row.session_id} className="shrink-0 font-mono text-xs text-muted">{shortSession(row.session_id)}</code>
  </li>
}

export function AgentCompactions() {
  const [attempt, setAttempt] = useState(0)
  const headingId = useId()
  const headingRef = useRef<HTMLHeadingElement>(null)
  const { value, latest: data, error, retry, cause } = useRead<MemoryCompactions>(
    (signal) => readMemoryCompactions(signal),
    `compactions-${attempt}`,
  )
  const focusHeading = () => {
    if (headingRef.current) focusLanding(headingRef.current)
  }

  return <section aria-labelledby={headingId} className="pb-6">
    <div className="flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-1 border-y border-line-strong bg-toolbar px-gutter py-2">
      <div className="flex min-w-0 flex-wrap items-baseline gap-x-3 gap-y-0.5">
        <h2 id={headingId} ref={headingRef} tabIndex={-1}
          className="m-0 font-mono text-sm font-medium text-fg outline-none focus-visible:focus-indicator">
          compactions {data && <span className="font-normal text-muted tabular-nums">{data.total_90d} in last 90 days</span>}
        </h2>
        <span className="min-w-0 text-xs text-muted wrap-anywhere max-[700px]:hidden">
          newest first. tokens are before compaction; kept for 90 days.
        </span>
      </div>
      <Button className="max-[700px]:min-h-target-coarse" busy={!error && !value && !!data}
        onClick={() => setAttempt((n) => n + 1)}>
        refresh
      </Button>
    </div>
    <p className="m-0 hidden border-b border-line-soft bg-stripe px-gutter py-1.5 text-xs text-muted wrap-anywhere max-[700px]:block">
      newest first. tokens are before compaction; kept for 90 days.
    </p>
    {error ? <StateMessage role="alert"
      message={failure(cause, 'cannot load compactions right now. try again in a moment.')}
      action={<Button className="max-[700px]:min-h-target-coarse" onClick={() => { focusHeading(); retry() }}>retry</Button>} />
      : !data ? <StateMessage message="loading compactions…" />
      : !data.items.length ? <StateMessage message="no compactions recorded yet." />
      : <>
        <ol className="m-0 list-none p-0">
          {data.items.map((row) => <CompactionRow key={row.id} row={row} />)}
        </ol>
        {data.total_90d > data.items.length && <p className="m-0 px-gutter py-2 font-mono text-xs text-muted tabular-nums">
          showing newest {data.items.length} of {data.total_90d} in the last 90 days.
        </p>}
      </>}
  </section>
}
