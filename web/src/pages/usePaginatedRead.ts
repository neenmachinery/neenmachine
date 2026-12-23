// Generation-safe paginated read owner for filtered lists (`ProposalsTab`, `CorrectionsTab`, `BatchesTab`,
// `PeopleOverview`, `PersonDetail`). Switching `scope` aborts all in-flight reads, clears prior-scope pages
// immediately, and ignores any late resolution or rejection from an earlier generation. Refreshing within the
// same `scope` keeps cached rows visible while refetching and surfaces stale-banner errors without dropping
// the last loaded view.
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

export type PaginatedReadOptions<TPage, TItem> = {
  scope: string
  refreshKey: number | string
  read: (cursor: number | null, signal: AbortSignal) => Promise<TPage>
  itemsOf: (page: TPage) => readonly TItem[]
  nextOf: (page: TPage) => number | null
  seqOf?: (item: TItem) => number
  idOf?: (item: TItem) => string
}

export type PaginatedReadResult<TPage, TItem> = {
  /** Fresh page-1 value from the current settled load, if any. */
  value: TPage | undefined
  /** Page 1 to display: fresh value, else last loaded page 1 for the same `scope`. */
  shown: TPage | undefined
  /** Flat items across page 1 and any appended pages for the current `scope`. */
  items: TItem[]
  /** Cursor for `loadOlder`, or null when exhausted or before page 1 loads. */
  nextBefore: number | null
  /** State of the active or last `loadOlder` attempt for this generation. */
  moreState: 'loading' | 'failed' | undefined
  /** Error cause of the failed `loadOlder` attempt, if any. */
  moreCause: unknown
  /** True when the current page-1 load failed (check `shown` to distinguish initial vs stale error). */
  error: boolean
  cause: unknown
  /** True while a page-1 request (initial or refresh) is in flight. */
  busy: boolean
  /** True when refreshing an already-loaded view of the same `scope`. */
  refreshing: boolean
  /** True when a refresh failed while cached rows of the same `scope` remain visible. */
  staleError: boolean
  /** First newly appended row's sequence when the final page removes the load-more button. */
  landingSeq: number | undefined
  /** First newly appended row's id (when `idOf` is set) when the final page removes the load-more button. */
  landingId: string | undefined
  clearLanding: () => void
  loadOlder: () => Promise<void>
  retry: () => void
  /** Patch one already-loaded item in place by `idOf` (cleared on next fresh page 1 or scope change). */
  patchItem: (fresh: TItem) => void
}

type State<TPage, TItem> = {
  scope: string
  loadGen: number
  settledGen: number
  fresh?: TPage
  error?: true
  cause?: unknown
  cached?: TPage
  extraPages: (readonly TItem[])[]
  nextBefore: number | null
  moreState?: 'loading' | 'failed'
  moreCause?: unknown
  landingSeq?: number
  landingId?: string
  patches: ReadonlyMap<string, TItem>
}

const EMPTY_PATCHES = new Map<string, never>()

function emptyState<TPage, TItem>(scope: string, loadGen = 0): State<TPage, TItem> {
  return { scope, loadGen, settledGen: 0, extraPages: [], nextBefore: null, patches: EMPTY_PATCHES }
}

export function usePaginatedRead<TPage, TItem>({
  scope,
  refreshKey,
  read,
  itemsOf,
  nextOf,
  seqOf,
  idOf,
}: PaginatedReadOptions<TPage, TItem>): PaginatedReadResult<TPage, TItem> {
  const [state, setState] = useState<State<TPage, TItem>>(() => emptyState(scope))
  const [retryCount, setRetryCount] = useState(0)

  const genRef = useRef(0)
  const initialCtrlRef = useRef<AbortController | null>(null)
  const moreCtrlRef = useRef<AbortController | null>(null)

  const readRef = useRef(read)
  const itemsOfRef = useRef(itemsOf)
  const nextOfRef = useRef(nextOf)
  const seqOfRef = useRef(seqOf)
  const idOfRef = useRef(idOf)
  readRef.current = read
  itemsOfRef.current = itemsOf
  nextOfRef.current = nextOf
  seqOfRef.current = seqOf
  idOfRef.current = idOf

  useEffect(() => {
    const gen = ++genRef.current
    initialCtrlRef.current?.abort()
    moreCtrlRef.current?.abort()
    moreCtrlRef.current = null

    const ctrl = new AbortController()
    initialCtrlRef.current = ctrl

    setState((prev) =>
      prev.scope === scope
        ? {
          ...prev,
          loadGen: gen,
          fresh: undefined,
          error: undefined,
          cause: undefined,
          moreState: prev.moreState === 'loading' ? undefined : prev.moreState,
          moreCause: prev.moreState === 'loading' ? undefined : prev.moreCause,
        }
        : emptyState(scope, gen),
    )

    void readRef.current(null, ctrl.signal).then(
      (page) => {
        if (ctrl.signal.aborted || genRef.current !== gen) return
        if (initialCtrlRef.current === ctrl) initialCtrlRef.current = null
        setState({
          scope,
          loadGen: gen,
          settledGen: gen,
          fresh: page,
          cached: page,
          extraPages: [],
          nextBefore: nextOfRef.current(page),
          patches: EMPTY_PATCHES,
        })
      },
      (cause) => {
        if (ctrl.signal.aborted || genRef.current !== gen) return
        if (initialCtrlRef.current === ctrl) initialCtrlRef.current = null
        setState((prev) =>
          prev.scope === scope && prev.loadGen === gen
            ? { ...prev, settledGen: gen, fresh: undefined, error: true, cause }
            : prev,
        )
      },
    )

    return () => {
      // Advance generation on cleanup so any un-aborted promise cannot land after scope change or unmount.
      if (genRef.current === gen) genRef.current = gen + 1
      ctrl.abort()
      if (initialCtrlRef.current === ctrl) initialCtrlRef.current = null
      moreCtrlRef.current?.abort()
      moreCtrlRef.current = null
    }
  }, [scope, refreshKey, retryCount])

  const loadOlder = useCallback(async () => {
    const loadGen = genRef.current
    if (
      moreCtrlRef.current
      || state.scope !== scope
      || state.loadGen !== loadGen
      || state.settledGen !== loadGen
      || state.nextBefore === null
    ) return

    const cursor = state.nextBefore
    const ctrl = new AbortController()
    moreCtrlRef.current = ctrl

    setState((prev) =>
      prev.scope === scope && prev.loadGen === loadGen
        ? { ...prev, moreState: 'loading', moreCause: undefined }
        : prev,
    )

    try {
      const page = await readRef.current(cursor, ctrl.signal)
      if (ctrl.signal.aborted || genRef.current !== loadGen) return
      if (moreCtrlRef.current === ctrl) moreCtrlRef.current = null
      const rows = itemsOfRef.current(page)
      const next = nextOfRef.current(page)
      setState((prev) => {
        if (prev.scope !== scope || prev.loadGen !== loadGen) return prev
        const getId = idOfRef.current
        let appended: readonly TItem[] = rows
        if (getId) {
          const seen = new Set<string>()
          const base = prev.fresh ?? prev.cached
          if (base) for (const item of itemsOfRef.current(base)) seen.add(getId(item))
          for (const extra of prev.extraPages) for (const item of extra) seen.add(getId(item))
          appended = rows.filter((item) => !seen.has(getId(item)))
        }
        const firstNew = appended[0]
        const landingSeq = next === null && firstNew && seqOfRef.current ? seqOfRef.current(firstNew) : undefined
        const landingId = next === null && firstNew && getId ? getId(firstNew) : undefined
        return {
          ...prev,
          extraPages: appended.length ? [...prev.extraPages, appended] : prev.extraPages,
          nextBefore: next,
          moreState: undefined,
          moreCause: undefined,
          landingSeq,
          landingId,
        }
      })
    } catch (moreCause) {
      if (ctrl.signal.aborted || genRef.current !== loadGen) return
      if (moreCtrlRef.current === ctrl) moreCtrlRef.current = null
      setState((prev) =>
        prev.scope === scope && prev.loadGen === loadGen
          ? { ...prev, moreState: 'failed', moreCause }
          : prev,
      )
    }
  }, [scope, state.scope, state.loadGen, state.settledGen, state.nextBefore])

  const clearLanding = useCallback(() => {
    setState((prev) =>
      prev.landingSeq === undefined && prev.landingId === undefined
        ? prev
        : { ...prev, landingSeq: undefined, landingId: undefined },
    )
  }, [])

  const retry = useCallback(() => {
    setRetryCount((n) => n + 1)
  }, [])

  const patchItem = useCallback((fresh: TItem) => {
    const getId = idOfRef.current
    if (!getId) return
    const key = getId(fresh)
    setState((prev) => {
      if (prev.scope !== scope) return prev
      const nextPatches = new Map(prev.patches)
      nextPatches.set(key, fresh)
      return { ...prev, patches: nextPatches }
    })
  }, [scope])

  const inScope = state.scope === scope
  const value = inScope ? state.fresh : undefined
  const shown = inScope ? (state.fresh ?? state.cached) : undefined
  const error = inScope && !!state.error
  const cause = inScope ? state.cause : undefined
  const busy = !inScope || state.loadGen === 0 || state.settledGen !== state.loadGen
  const refreshing = busy && !!shown
  const staleError = error && !!shown

  const items = useMemo(() => {
    if (!shown) return []
    const raw = [...itemsOfRef.current(shown), ...state.extraPages.flat()]
    const getId = idOfRef.current
    if (!getId) return raw
    const out: TItem[] = []
    const seen = new Set<string>()
    for (const item of raw) {
      const key = getId(item)
      if (seen.has(key)) continue
      seen.add(key)
      out.push(state.patches.get(key) ?? item)
    }
    return out
  }, [shown, state.extraPages, state.patches])

  return {
    value,
    shown,
    items,
    nextBefore: inScope ? state.nextBefore : null,
    moreState: inScope ? state.moreState : undefined,
    moreCause: inScope ? state.moreCause : undefined,
    error,
    cause,
    busy,
    refreshing,
    staleError,
    landingSeq: inScope ? state.landingSeq : undefined,
    landingId: inScope ? state.landingId : undefined,
    clearLanding,
    loadOlder,
    retry,
    patchItem,
  }
}
