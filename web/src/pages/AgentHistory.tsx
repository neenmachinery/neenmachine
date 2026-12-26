// Read-only legacy conversations (NM-248: web makes no new conversations; old ones stay readable).
import { useEffect, useRef, useState } from 'react'
import { Ago } from '../Time'
import { Button, Note, StateMessage } from '../ui'
import { useUrlParams } from '../urlParams'
import { plainPreview } from './agentApi'
import { type LegacyRow, type LegacySnapshot, readHistory, readLegacy } from './agentMainApi'
import { AgentTranscript } from './AgentTranscript'
import { Link, useNavigate } from 'react-router'
import { usePanelLanding } from './agentPanels'

// `key` names what `read` loads: a new key reads again, a new function alone does not. `cause` is what the failed read
// threw; `latest` is the last value of any key, for a view that keeps showing it while a new key reads.
export function useRead<T>(read: (signal: AbortSignal) => Promise<T>, key: string) {
  const [result, setResult] = useState<{ key: string; value?: T; error?: true; cause?: unknown }>()
  const [latest, setLatest] = useState<T>()
  const [attempt, setAttempt] = useState(0)
  const reader = useRef(read)
  reader.current = read
  useEffect(() => {
    const ctrl = new AbortController()
    void reader.current(ctrl.signal).then((value) => { if (!ctrl.signal.aborted) { setResult({ key, value }); setLatest(value) } },
      (cause) => { if (!ctrl.signal.aborted) setResult({ key, error: true, cause }) })
    return () => ctrl.abort()
  }, [key, attempt])
  const current = result?.key === key ? result : undefined
  return { value: current?.value, error: !!current?.error, cause: current?.cause, latest, retry: () => setAttempt((n) => n + 1) }
}

function Detail({ id, onBack }: { id: string; onBack: () => void }) {
  const { value, error, retry } = useRead<LegacySnapshot>((signal) => readLegacy(id, signal), id)
  const heading = useRef<HTMLHeadingElement>(null)
  usePanelLanding(() => heading.current?.focus({ preventScroll: true }))
  return <section className="flex min-h-0 flex-1 flex-col" aria-labelledby="legacy-detail-title">
    {/* The one bar of the detail. On the phone the title takes its own row below the back button. */}
    <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 bg-toolbar px-gutter py-2">
      <Button onClick={onBack}>back to history</Button>
      <h3 id="legacy-detail-title" ref={heading} tabIndex={-1} className="m-0 min-w-0 flex-1 font-mono text-base/[21px] font-normal wrap-anywhere outline-none focus-visible:focus-indicator focus-visible:outline-offset-3 max-[700px]:order-last max-[700px]:basis-full">
        {value?.title ?? 'conversation'}
      </h3>
      <span className="ms-auto font-mono text-2xs text-muted">read-only</span>
    </div>
    {error ? <StateMessage role="alert" message="cannot load this conversation." action={<Button onClick={retry}>retry</Button>} />
      : <AgentTranscript view={{ messages: value?.messages ?? [], live: [], running: false, loaded: !!value }}
        sending={false} />}
  </section>
}

export function AgentHistory({ onClose }: { onClose: () => void }) {
  const { value: rows, error, retry } = useRead<LegacyRow[]>(readHistory, 'history')
  const params = useUrlParams()
  const open = params.get('history')
  const navigate = useNavigate()
  const opener = useRef<string>(undefined)
  const heading = useRef<HTMLHeadingElement>(null)
  const list = useRef<HTMLOListElement>(null)
  usePanelLanding(() => heading.current?.focus({ preventScroll: true }))
  useEffect(() => {
    if (open || !opener.current) return
    list.current?.querySelector<HTMLAnchorElement>(`[data-conversation="${CSS.escape(opener.current)}"]`)?.focus()
  }, [open])
  return <section className="flex min-h-0 flex-1 flex-col" aria-labelledby="legacy-history-title">
    <div className={`flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-1 bg-toolbar px-gutter py-2 ${open ? 'hidden' : ''}`}>
      <h2 id="legacy-history-title" ref={heading} tabIndex={-1} className="m-0 font-mono text-base/[21px] font-normal outline-none focus-visible:focus-indicator focus-visible:outline-offset-3">
        legacy history <span className="text-(length:--text-2xs) text-muted">read-only</span>
      </h2>
      <Button onClick={onClose}>back to main agent</Button>
    </div>
    {open ? <Detail key={open} id={open} onBack={() => navigate('/agent?history', { replace: true })} />
      : <div className="min-h-0 flex-1 overflow-y-auto" role="region" aria-label="legacy conversations" tabIndex={0}>
        <Note className="mx-gutter! my-3! max-w-none! text-xs!">conversations from before the main thread. you can read them; new messages go to the main agent.</Note>
        {error ? <StateMessage role="alert" message="cannot load legacy history." action={<Button onClick={retry}>retry</Button>} />
          : !rows ? <StateMessage message="loading legacy history…" />
          : !rows.length ? <StateMessage message="no legacy conversations." />
          : <ol className="m-0 list-none p-0" ref={list}>{rows.map((row) => <li key={row.id} className="odd:bg-stripe">
            <Link to={`/agent?${new URLSearchParams({ history: row.id })}`} data-conversation={row.id} className="grid min-w-0 grid-cols-[minmax(0,1fr)] min-h-[47px] cursor-pointer gap-1 border-0 bg-transparent px-gutter py-2 text-start font-mono text-fg outline-none focus-visible:focus-indicator [@media(hover:hover)_and_(pointer:fine)]:hover:bg-hover"
              onClick={() => { opener.current = row.id }}>
              <span className="flex min-w-0 flex-wrap items-baseline justify-between gap-x-3">
                <span className="min-w-0 font-mono text-base/[21px] wrap-anywhere">{row.title}</span>
                <span className="flex items-baseline gap-x-2 font-mono text-(length:--text-2xs) text-muted tabular-nums">{row.archived_at && <span>archived</span>}<Ago iso={row.updated_at} /></span>
              </span>
              <span className="text-2xs text-muted wrap-anywhere">{plainPreview(row.preview) || 'no messages'}</span>
            </Link>
          </li>)}</ol>}
      </div>}
  </section>
}
