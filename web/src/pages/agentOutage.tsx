// The one owner of problem announcements on an agent surface (the /agent page with its panels, the dock, the accounts
// dialog). Every agent data read and every write runs through a helper here (check/agent-alerts.test.ts fails on any
// other call of the api layer): `useOwnedRead` / `useOwnedValue` for a read, `useOwnedWrite` for a write. Each helper
// keeps its own result, registers its own failure with the surface, and has its own retry that runs that read (GET)
// again and nothing else; no two reads share an attempt. The surface's one `SurfaceAlert`, placed once by the surface,
// lists every current problem in one line: failed reads first, then refused writes. Its one retry calls only the
// rereads of what failed; it never replays a write. Text next to a control stays plain, tied with `aria-describedby`.
import { createContext, type ReactNode, useCallback, useContext, useId, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react'
import { AgentRefusal } from './agentApi'
import { MainRefusal } from './agentMainApi'
import { Button } from '../ui'

// `retry` reads again (GET only); `read`: a read failed, rather than a write or field refused.
export type Problem = { text: string; read: boolean; retry?: () => void }
class Owner {
  private entries = new Map<string, Problem>()
  private listeners = new Set<() => void>()
  private version = 0
  subscribe = (listener: () => void) => { this.listeners.add(listener); return () => { this.listeners.delete(listener) } }
  snapshot = () => this.version
  set(key: string, entry: Problem | undefined) {
    const old = this.entries.get(key)
    if (!entry) { if (!old) return; this.entries.delete(key) }
    else if (old && old.text === entry.text && old.read === entry.read) { old.retry = entry.retry; return }
    else this.entries.set(key, entry)
    this.version++
    for (const listener of this.listeners) listener()
  }
  line() {
    const entries = [...this.entries.values()]
    const ordered = [...entries.filter((entry) => entry.read), ...entries.filter((entry) => !entry.read)]
    return {
      // Two readers that failed the same way (two step details) are one sentence.
      text: [...new Set(ordered.map((entry) => entry.text))].join(' '),
      retries: entries.filter((entry) => entry.retry).map((entry) => entry.retry!),
    }
  }
}

const Surface = createContext<Owner | null>(null)

export function OutageSurface({ children }: { children: ReactNode }) {
  const owner = useRef<Owner>(null)
  owner.current ??= new Owner()
  return <Surface value={owner.current}>{children}</Surface>
}

function useOwner() {
  const owner = useContext(Surface)
  if (!owner) throw new Error('an agent problem reported outside an OutageSurface')
  return owner
}

// Registers `problem` (or clears it) with the surface it is rendered in; a `shared` helper registers nothing here.
function useProblem(problem: Problem | undefined, shared = false) {
  const surface = useContext(Surface)
  if (!surface && !shared) throw new Error('an agent problem reported outside an OutageSurface')
  const owner = shared ? null : surface
  const key = useId()
  useLayoutEffect(() => { owner?.set(key, problem) }, [owner, key, problem?.text, problem?.read, problem?.retry])
  useLayoutEffect(() => () => owner?.set(key, undefined), [owner, key])
}

// What a failure says on the surface: a sentence (with the read's retry), a sentence that reading again cannot change
// (`retry: false`: not found, unsupported), or nothing (the view says it another way, or the view is closed).
export type Failure = string | false | null | undefined | { text: string; retry: false }
const problemOf = (failure: Failure, read: boolean, retry?: () => void): Problem | undefined => !failure ? undefined
  : typeof failure === 'string' ? { text: failure, read, retry } : { text: failure.text, read }

type Settle<T> = { value?: (value: T) => void; error?: (cause: unknown) => void }
export type OwnedRead<T> = {
  // Runs `read` and hands its answer to `settle`; a newer run, `abort`, and unmounting drop the older one.
  run: (read: (signal: AbortSignal) => Promise<T>, settle?: Settle<T>) => Promise<void>
  abort: () => void
  // Runs the last read again, with the same `settle`.
  retry: () => void
  reading: boolean
  failed: boolean
  cause: unknown
  // The failure as registered: a `shared` read (one that lives above the surfaces) is shown by each surface with
  // `useShown`.
  problem: Problem | undefined
}

// One read of agent data with its own answer, its own failure on the surface, and its own retry. `describe` says what
// the failure is (it runs at render, so the text follows the view). `shared`: the read lives above the surfaces (the
// resident thread), so it does not register here; each surface that shows it calls `useShown(read.problem)`.
// `again`: a read that runs in its own loop (a poll, a reconnect) retries by running the loop's next attempt now.
// `land`: where the retry puts focus first (the view's heading), so the reader is where the answer arrives.
export type ReadOptions = { shared?: boolean; again?: () => void; land?: () => void }
export function useOwnedRead<T>(describe: (cause: unknown) => Failure, { shared = false, again, land }: ReadOptions = {}): OwnedRead<T> {
  const [state, setState] = useState<{ reading: boolean; failed: boolean; cause?: unknown }>({ reading: false, failed: false })
  const current = useRef<AbortController>(undefined)
  const last = useRef<{ read: (signal: AbortSignal) => Promise<T>; settle?: Settle<T> }>(undefined)
  const run = useCallback((read: (signal: AbortSignal) => Promise<T>, settle?: Settle<T>) => {
    current.current?.abort()
    const ctrl = new AbortController()
    current.current = ctrl
    last.current = { read, settle }
    setState((old) => old.reading ? old : { ...old, reading: true })
    return read(ctrl.signal).then((value) => {
      if (ctrl.signal.aborted) return
      setState({ reading: false, failed: false })
      settle?.value?.(value)
    }, (cause) => {
      if (ctrl.signal.aborted) return
      setState({ reading: false, failed: true, cause })
      settle?.error?.(cause)
    })
  }, [])
  const abort = useCallback(() => {
    current.current?.abort()
    current.current = undefined
    setState((old) => old.reading ? { ...old, reading: false } : old)
  }, [])
  const rerun = useCallback(() => { if (last.current) void run(last.current.read, last.current.settle) }, [run])
  const retry = land ? () => { land(); (again ?? rerun)() } : again ?? rerun
  useLayoutEffect(() => () => current.current?.abort(), [])
  const problem = problemOf(state.failed && describe(state.cause), true, retry)
  useProblem(problem, shared)
  return { run, abort, retry, reading: state.reading, failed: state.failed, cause: state.cause, problem }
}

// Shows a `shared` read's or write's problem on this surface.
export function useShown(problem: Problem | undefined) { useProblem(problem) }

// A read named by `key` (a new key reads again; a new `read` alone does not), off while `read` is undefined. `value`
// is the answer for this key; `latest` the last answer of any key, for a view that keeps it while a new key reads.
export function useOwnedValue<T>(read: ((signal: AbortSignal) => Promise<T>) | undefined, key: string,
  describe: (cause: unknown) => Failure, options?: ReadOptions) {
  const [result, setResult] = useState<{ key: string; value?: T; error?: true }>()
  const [latest, setLatest] = useState<T>()
  const reader = useRef(read)
  reader.current = read
  const on = !!read
  const owned = useOwnedRead<T>((cause) => result?.key === key && result.error ? describe(cause) : false, options)
  const { run, abort } = owned
  useLayoutEffect(() => {
    if (!on) return
    void run((signal) => reader.current!(signal), { value: (value) => { setResult({ key, value }); setLatest(value) },
      error: () => setResult({ key, error: true }) })
    return abort
  }, [key, on, run, abort])
  const now = result?.key === key ? result : undefined
  return { value: now?.value, error: !!now?.error, cause: owned.cause, latest, reading: owned.reading, retry: owned.retry }
}

// The refusal text of a failed write: the server's own lowercase reason, else that the write may or may not have run.
export const refusalText = (cause: unknown, unconfirmed = 'not confirmed. check before trying again.') =>
  cause instanceof MainRefusal || cause instanceof AgentRefusal ? cause.message : unconfirmed

export type OwnedWrite = {
  // Runs `send`; its failure is registered (described by `describe`, else the hook's) until the next run with the same
  // `key` or `clear`, and thrown on to the caller for the text at the control. Writes on separate things (one test per
  // server) each pass their own `key`, so one's outcome never replaces another's.
  run: <T>(send: () => Promise<T>, describe?: (cause: unknown) => Failure, key?: string) => Promise<T>
  // An outcome the server answered that is still a refusal (a stale revision): registered the same way.
  report: (failure: Failure, key?: string) => void
  // Clears one key's outcome, or every outcome.
  clear: (key?: string) => void
  failed: boolean
  cause: unknown
  problem: Problem | undefined
}

type Outcome = { cause?: unknown; describe?: (cause: unknown) => Failure; failure?: Failure }

// One write (or one kind of write) with its own outcome on the surface. `retry`, when given, only reads again what
// the write left unknown (GET); a write is never replayed. `outcome`: what the writes' state says while no failure of
// a run is held (a stale view, a refused paste the server answered). `shared`: as for `useOwnedRead`.
export function useOwnedWrite(describe: (cause: unknown) => Failure = refusalText,
  { retry, outcome: shown, shared = false }: { retry?: () => void; outcome?: Failure; shared?: boolean } = {}): OwnedWrite {
  const [outcomes, setOutcomes] = useState<ReadonlyMap<string, Outcome>>(new Map())
  const put = useCallback((key: string, outcome?: Outcome) => setOutcomes((old) => {
    if (!outcome && !old.has(key)) return old
    const next = new Map(old)
    if (outcome) next.set(key, outcome); else next.delete(key)
    return next
  }), [])
  const run = useCallback(async <T,>(send: () => Promise<T>, describeThis?: (cause: unknown) => Failure, key = '') => {
    put(key)
    try { return await send() }
    catch (cause) { put(key, { cause, describe: describeThis }); throw cause }
  }, [put])
  const report = useCallback((failure: Failure, key = '') => put(key, failure ? { failure } : undefined), [put])
  const clear = useCallback((key?: string) => key === undefined ? setOutcomes((old) => old.size ? new Map() : old) : put(key), [put])
  const failures = [...outcomes.values()].map((outcome) => outcome.failure ?? (outcome.describe ?? describe)(outcome.cause))
  const texts = [...failures, failures.some(Boolean) ? undefined : shown]
    .map((failure) => !failure ? '' : typeof failure === 'string' ? failure : failure.text).filter(Boolean)
  const problem = texts.length ? { text: texts.join(' '), read: false, retry } : undefined
  useProblem(problem, shared)
  const own = outcomes.get('')
  return { run, report, clear, failed: !!own && !!(own.failure ?? (own.describe ?? describe)(own.cause)), cause: own?.cause, problem }
}

export const lineText = 'm-0 wrap-anywhere text-[color:color-mix(in_srgb,var(--color-fg)_70%,var(--color-danger))] outline-none focus-visible:focus-indicator'

// The surface's one alert region: always mounted, shown only while there is a problem (a role=alert that appears is
// announced), so an empty region takes no space and is not in the accessibility tree.
export function SurfaceAlert({ className = 'px-gutter py-2' }: { className?: string }) {
  const owner = useOwner()
  useSyncExternalStore(owner.subscribe, owner.snapshot)
  const { text, retries } = owner.line()
  return <div className={`agent-alert ${text ? 'flex' : 'hidden'} flex-wrap items-baseline gap-x-[12px] gap-y-[6px] ${className}`}>
    <p role="alert" className={lineText}>{text}</p>
    {retries.length > 0 && <Button onClick={() => { for (const retry of retries) retry() }}>retry</Button>}
  </div>
}
