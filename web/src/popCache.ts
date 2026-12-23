import type { DataRouter, DataStrategyFunction, DataStrategyFunctionArgs, DataStrategyMatch, DataStrategyResult, Location } from 'react-router'

// Bounded in-memory LRU cache for cache-first browser POP route loader data (NM-156).
// Private router-data helper composed into main.tsx's DataStrategyFunction.
export const POP_CACHE_MAX_ENTRIES = 20
const MAX_TRACKED_REVALIDATIONS = 64
const REDIRECT_STATUSES = new Set([301, 302, 303, 307, 308])

export type PopCacheGateArgs = Pick<DataStrategyFunctionArgs, 'unstable_initiator' | 'unstable_navigationType' | 'fetcherKey'> & {
  request: Pick<Request, 'method'>
}

export function canonicalRequestUrl(rawUrl: string): string {
  const url = new URL(rawUrl)
  url.hash = ''
  url.searchParams.sort()
  const search = url.searchParams.toString()
  return `${url.origin}${url.pathname}${search ? `?${search}` : ''}`
}

export function canonicalLocationKey(location: Pick<Location, 'pathname' | 'search'>): string {
  const params = new URLSearchParams(location.search)
  params.sort()
  const search = params.toString()
  return `${location.pathname}${search ? `?${search}` : ''}`
}

export function cacheKey(routeId: string, canonicalUrl: string): string {
  return `${routeId}\0${canonicalUrl}`
}

function isResponseLike(value: unknown): value is Response {
  if (value === null || typeof value !== 'object') return false
  const candidate = value as Partial<Response>
  return typeof candidate.status === 'number'
    && typeof candidate.statusText === 'string'
    && typeof candidate.headers === 'object'
    && candidate.headers !== null
    && 'body' in candidate
    && candidate.body !== undefined
}

export function isRedirectDataResult(result: DataStrategyResult): boolean {
  return isResponseLike(result.result) && REDIRECT_STATUSES.has(result.result.status)
}

function cloneCacheValue(value: unknown): { ok: true; value: unknown } | { ok: false } {
  if (!isResponseLike(value)) return { ok: true, value }
  if (typeof value.clone !== 'function' || value.bodyUsed) return { ok: false }
  try {
    return { ok: true, value: value.clone() }
  } catch {
    // A locked response body can throw even when bodyUsed is false.
    return { ok: false }
  }
}

export function shouldClearPopCache(args: PopCacheGateArgs): boolean {
  const method = args.request.method.toUpperCase()
  return method !== 'GET' && method !== 'HEAD'
}

export function canReadPopCache(args: PopCacheGateArgs, bypassActive: boolean): boolean {
  if (bypassActive) return false
  return args.request.method.toUpperCase() === 'GET'
    && args.unstable_initiator === 'navigation'
    && args.unstable_navigationType === 'POP'
    && args.fetcherKey === null
}

export function canPopulatePopCache(args: PopCacheGateArgs, bypassActive: boolean): boolean {
  if (bypassActive) return false
  return args.request.method.toUpperCase() === 'GET'
    && args.unstable_initiator === 'navigation'
    && (args.unstable_navigationType === 'PUSH'
      || args.unstable_navigationType === 'REPLACE'
      || args.unstable_navigationType === 'POP')
    && args.fetcherKey === null
}

export type PopRouteCache = {
  readonly size: number
  keys(): string[]
  clear(): void
  getAll(routeIds: readonly string[], canonicalUrl: string): unknown[] | null
  setAll(items: readonly { routeId: string; value: unknown }[], canonicalUrl: string): boolean
}

export function createPopRouteCache(maxEntries = POP_CACHE_MAX_ENTRIES): PopRouteCache {
  const entries = new Map<string, unknown>()
  return {
    get size() {
      return entries.size
    },
    keys() {
      return [...entries.keys()]
    },
    clear() {
      entries.clear()
    },
    getAll(routeIds, canonicalUrl) {
      if (routeIds.length === 0) return null
      const keys = routeIds.map((routeId) => cacheKey(routeId, canonicalUrl))
      for (const key of keys) {
        if (!entries.has(key)) return null
      }
      const prepared: unknown[] = []
      for (const key of keys) {
        const cloned = cloneCacheValue(entries.get(key))
        if (!cloned.ok) return null
        prepared.push(cloned.value)
      }
      for (const key of keys) {
        const stored = entries.get(key)
        entries.delete(key)
        entries.set(key, stored)
      }
      return prepared
    },
    setAll(items, canonicalUrl) {
      if (items.length === 0 || items.length > maxEntries) return false
      const prepared: { key: string; value: unknown }[] = []
      for (const item of items) {
        const cloned = cloneCacheValue(item.value)
        if (!cloned.ok) return false
        prepared.push({ key: cacheKey(item.routeId, canonicalUrl), value: cloned.value })
      }
      for (const { key, value } of prepared) {
        entries.delete(key)
        entries.set(key, value)
      }
      while (entries.size > maxEntries) {
        const oldest = entries.keys().next().value
        if (oldest === undefined) break
        entries.delete(oldest)
      }
      return true
    },
  }
}

export type PopCacheControllerOptions = {
  maxEntries?: number
  scheduleMicrotask?: (fn: () => void) => void
}

export type PopCacheController = {
  readonly cache: PopRouteCache
  dataStrategy: DataStrategyFunction
  attachRouter(router: DataRouter): () => void
}

function resolveMatches(matches: DataStrategyMatch[], cached?: unknown[]): Promise<DataStrategyResult[]> {
  return Promise.all(matches.map((match, index) =>
    cached === undefined ? match.resolve() : match.resolve(() => cached[index]),
  ))
}

function resultsByRoute(matches: DataStrategyMatch[], results: DataStrategyResult[]) {
  return Object.fromEntries(matches.map(({ route }, index) => [route.id, results[index]]))
}

function hasSuccessfulData(request: Request, results: DataStrategyResult[]): boolean {
  return !request.signal.aborted
    && results.every((result) => result.type === 'data' && !isRedirectDataResult(result))
}

export function createPopCacheController(options: PopCacheControllerOptions = {}): PopCacheController {
  const cache = createPopRouteCache(options.maxEntries ?? POP_CACHE_MAX_ENTRIES)
  const schedule = options.scheduleMicrotask ?? queueMicrotask
  let hitSeq = 0
  let pendingHit: { token: number; locationPath: string } | null = null
  let activeBypassToken: number | null = null
  const scheduledRevalidations = new Set<string>()
  let detach: (() => void) | undefined

  function readCachedMatches(args: DataStrategyFunctionArgs, bypass: boolean, canonicalUrl: string, matches: DataStrategyMatch[]) {
    if (!canReadPopCache(args, bypass)) return null
    return cache.getAll(matches.map((match) => match.route.id), canonicalUrl)
  }

  function populateCache(
    args: DataStrategyFunctionArgs,
    bypass: boolean,
    canonicalUrl: string,
    matches: DataStrategyMatch[],
    results: DataStrategyResult[],
  ) {
    if (!canPopulatePopCache(args, bypass) || !hasSuccessfulData(args.request, results)) return
    const storable = matches.flatMap((match, index) =>
      match.route.loader !== undefined || results[index].result !== undefined
        ? [{ routeId: match.route.id, value: results[index].result }]
        : [],
    )
    if (storable.length > 0) cache.setAll(storable, canonicalUrl)
  }

  const dataStrategy: DataStrategyFunction = async (args) => {
    const loading = args.matches.filter((match) => match.shouldCallHandler())

    if (shouldClearPopCache(args)) {
      cache.clear()
      if (args.fetcherKey === null) pendingHit = null
      if (loading.length === 0) return {}
      return resultsByRoute(loading, await resolveMatches(loading))
    }

    const bypass = activeBypassToken !== null && args.fetcherKey === null
    if (bypass) activeBypassToken = null

    const isNavigation = args.unstable_initiator === 'navigation' && args.fetcherKey === null
    if (loading.length === 0) {
      if (isNavigation) pendingHit = null
      return {}
    }

    const canonicalUrl = canonicalRequestUrl(args.request.url)
    const cached = readCachedMatches(args, bypass, canonicalUrl, loading)
    if (cached !== null) {
      const results = await resolveMatches(loading, cached)
      pendingHit = hasSuccessfulData(args.request, results)
        ? { token: ++hitSeq, locationPath: canonicalLocationKey(new URL(canonicalUrl)) }
        : null
      return resultsByRoute(loading, results)
    }

    if (isNavigation) pendingHit = null
    const results = await resolveMatches(loading)
    populateCache(args, bypass, canonicalUrl, loading, results)
    return resultsByRoute(loading, results)
  }

  function attachRouter(router: DataRouter) {
    detach?.()
    pendingHit = null
    activeBypassToken = null
    scheduledRevalidations.clear()
    detach = router.subscribe((state) => {
      if (!pendingHit) return
      if (state.navigation.state !== 'idle') {
        if (
          state.navigation.historyAction !== 'POP'
          || !state.navigation.location
          || canonicalLocationKey(state.navigation.location) !== pendingHit.locationPath
        ) {
          pendingHit = null
        }
        return
      }
      const hit = pendingHit
      pendingHit = null
      if (state.historyAction !== 'POP') return
      if (state.errors && Object.keys(state.errors).length > 0) return
      if (canonicalLocationKey(state.location) !== hit.locationPath) return
      const dedupeKey = `${state.location.key}\0${hit.token}`
      if (scheduledRevalidations.has(dedupeKey)) return
      scheduledRevalidations.add(dedupeKey)
      if (scheduledRevalidations.size > MAX_TRACKED_REVALIDATIONS) {
        const oldest = scheduledRevalidations.values().next().value
        if (oldest !== undefined) scheduledRevalidations.delete(oldest)
      }
      const committedKey = state.location.key
      schedule(() => {
        if (router.state.navigation.state !== 'idle') return
        if (router.state.location.key !== committedKey) return
        if (canonicalLocationKey(router.state.location) !== hit.locationPath) return
        if (router.state.revalidation === 'loading') return
        activeBypassToken = hit.token
        const revalidation = router.revalidate()
        void Promise.resolve(revalidation).finally(() => {
          if (activeBypassToken === hit.token) activeBypassToken = null
        })
      })
    })
    return () => {
      detach?.()
      detach = undefined
    }
  }

  return { cache, dataStrategy, attachRouter }
}
