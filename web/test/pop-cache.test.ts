import { describe, expect, test } from 'bun:test'
import {
  createMemoryRouter,
  redirect,
  replace,
  type DataStrategyFunctionArgs,
  type DataStrategyMatch,
  type DataStrategyResult,
} from 'react-router'
import {
  POP_CACHE_MAX_ENTRIES,
  cacheKey,
  canPopulatePopCache,
  canReadPopCache,
  canonicalLocationKey,
  canonicalRequestUrl,
  createPopCacheController,
  createPopRouteCache,
  isRedirectDataResult,
  shouldClearPopCache,
  type PopCacheGateArgs,
} from '../src/popCache'

function waitUntilIdle(
  router: ReturnType<typeof createMemoryRouter>,
  predicate: () => boolean,
  { timeout = 2000, description = 'router state' } = {},
): Promise<void> {
  if (router.state.navigation.state === 'idle' && router.state.revalidation === 'idle' && predicate()) {
    return Promise.resolve()
  }
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      unsub()
      reject(new Error(`timed out waiting for ${description}`))
    }, timeout)
    const unsub = router.subscribe((state) => {
      if (state.navigation.state === 'idle' && state.revalidation === 'idle' && predicate()) {
        clearTimeout(timer)
        unsub()
        resolve()
      }
    })
  })
}

function makeDeferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej })
  return { promise, resolve, reject }
}

const CACHED_COMMIT_TIMEOUT = 10_000
const HELD_POP_TEST_TIMEOUT = CACHED_COMMIT_TIMEOUT + 5_000

async function assertCachedPopBeforeLoaderRelease(
  router: ReturnType<typeof createMemoryRouter>,
  pathname: string,
  gate: ReturnType<typeof makeDeferred<void>>,
  assertCommit: () => void,
) {
  const navigation = router.navigate(-1)
  const drained = navigation.catch(() => {})
  try {
    await waitUntilIdle(router, () => router.state.location.pathname === pathname, {
      timeout: CACHED_COMMIT_TIMEOUT,
      description: `cached POP commit to ${pathname} before loader release`,
    })
    assertCommit()
  } finally {
    // A cold POP cannot commit until this gate opens. Drain it even on assertion failure.
    gate.resolve()
    await drained
  }
  await navigation
}

function makeMockMatch(
  routeId: string,
  opts: {
    shouldCall?: boolean
    hasLoader?: boolean
    onResolve?: (override?: () => unknown) => Promise<DataStrategyResult> | DataStrategyResult
  } = {},
) {
  const calls: { hadOverride: boolean }[] = []
  const match = {
    params: {},
    pathname: routeId,
    pathnameBase: routeId,
    route: {
      id: routeId,
      path: routeId,
      loader: opts.hasLoader === false ? undefined : (() => null),
    },
    shouldLoad: opts.shouldCall ?? true,
    shouldRevalidateArgs: null,
    shouldCallHandler: () => opts.shouldCall ?? true,
    resolve: async (handlerOverride?: () => unknown): Promise<DataStrategyResult> => {
      calls.push({ hadOverride: typeof handlerOverride === 'function' })
      if (opts.onResolve) return await opts.onResolve(handlerOverride)
      if (handlerOverride) return { type: 'data', result: await handlerOverride() }
      return { type: 'data', result: { routeId, fresh: true } }
    },
  } as unknown as DataStrategyMatch
  return { match, calls }
}

function makeStrategyArgs(
  overrides: Partial<DataStrategyFunctionArgs> & { url?: string; method?: string; signal?: AbortSignal } = {},
): DataStrategyFunctionArgs {
  const { url = 'http://localhost/board', method = 'GET', signal, ...rest } = overrides
  const request = new Request(url, { method, signal })
  return {
    request,
    params: {},
    context: {} as DataStrategyFunctionArgs['context'],
    matches: [],
    runClientMiddleware: async (cb) => cb(makeStrategyArgs(overrides)),
    unstable_initiator: 'navigation',
    unstable_navigationType: 'POP',
    fetcherKey: null,
    ...rest,
  } as DataStrategyFunctionArgs
}

describe('canonical URL & key normalization', () => {
  test('strips hash, drops empty query, and sorts params stably', () => {
    expect(canonicalRequestUrl('http://127.0.0.1:4173/tasks?b=2&a=1#section')).toBe('http://127.0.0.1:4173/tasks?a=1&b=2')
    expect(canonicalRequestUrl('http://127.0.0.1:4173/tasks?a=1&b=2')).toBe('http://127.0.0.1:4173/tasks?a=1&b=2')
    expect(canonicalRequestUrl('http://127.0.0.1:4173/tasks?tag=first&tag=second&a=0')).toBe('http://127.0.0.1:4173/tasks?a=0&tag=first&tag=second')
    expect(canonicalRequestUrl('http://127.0.0.1:4173/board?#top')).toBe('http://127.0.0.1:4173/board')
    expect(canonicalLocationKey({ pathname: '/tasks', search: '?b=2&a=1' })).toBe('/tasks?a=1&b=2')
    expect(cacheKey('/board', 'http://localhost/board')).toBe('/board\0http://localhost/board')
  })
})

describe('bounded LRU POP route cache', () => {
  test('bounds entries to 20 and evicts least recently used', () => {
    expect(POP_CACHE_MAX_ENTRIES).toBe(20)
    const cache = createPopRouteCache()
    for (let i = 1; i <= 20; i += 1) {
      expect(cache.setAll([{ routeId: '/item', value: { i } }], `http://localhost/item?i=${i}`)).toBe(true)
    }
    expect(cache.size).toBe(20)
    // Touch entry 1 so entry 2 becomes least recently used.
    expect(cache.getAll(['/item'], 'http://localhost/item?i=1')).toEqual([{ i: 1 }])
    // Inserting entry 21 must evict entry 2, keeping entry 1.
    expect(cache.setAll([{ routeId: '/item', value: { i: 21 } }], 'http://localhost/item?i=21')).toBe(true)
    expect(cache.size).toBe(20)
    expect(cache.getAll(['/item'], 'http://localhost/item?i=2')).toBeNull()
    expect(cache.getAll(['/item'], 'http://localhost/item?i=1')).toEqual([{ i: 1 }])
    expect(cache.getAll(['/item'], 'http://localhost/item?i=21')).toEqual([{ i: 21 }])
  })

  test('enforces all-or-cold across multiple matches without mutating LRU order on partial miss', () => {
    const cache = createPopRouteCache(3)
    cache.setAll([{ routeId: 'parent', value: 'p1' }], 'http://localhost/p/1')
    cache.setAll([{ routeId: 'other', value: 'o1' }], 'http://localhost/other')
    cache.setAll([{ routeId: 'other2', value: 'o2' }], 'http://localhost/other2')
    // Partial miss: parent exists, child is missing -> returns null and must NOT refresh parent.
    expect(cache.getAll(['parent', 'child'], 'http://localhost/p/1')).toBeNull()
    // Adding a 4th entry must evict 'parent' (still oldest).
    cache.setAll([{ routeId: 'other3', value: 'o3' }], 'http://localhost/other3')
    expect(cache.getAll(['parent'], 'http://localhost/p/1')).toBeNull()
    expect(cache.getAll(['other'], 'http://localhost/other')).toEqual(['o1'])
  })

  test('clones Response payloads cleanly and refuses already-consumed Responses', async () => {
    const cache = createPopRouteCache()
    const res = new Response(JSON.stringify({ ok: 1 }), { headers: { 'Content-Type': 'application/json' } })
    expect(cache.setAll([{ routeId: '/r', value: res }], 'http://localhost/r')).toBe(true)
    // Consume original response as React Router would; cached hits must still be readable.
    expect(await res.json()).toEqual({ ok: 1 })
    const hit1 = cache.getAll(['/r'], 'http://localhost/r')
    const hit2 = cache.getAll(['/r'], 'http://localhost/r')
    expect(await (hit1![0] as Response).json()).toEqual({ ok: 1 })
    expect(await (hit2![0] as Response).json()).toEqual({ ok: 1 })

    const used = new Response('already-read')
    await used.text()
    expect(cache.setAll([{ routeId: '/used', value: used }], 'http://localhost/used')).toBe(false)
    expect(cache.getAll(['/used'], 'http://localhost/used')).toBeNull()
  })

  test('treats a throwing clone on an unused response as uncacheable', () => {
    const cache = createPopRouteCache()
    const url = 'http://localhost/r'
    const locked = {
      status: 200,
      statusText: 'OK',
      headers: new Headers(),
      body: { locked: true },
      bodyUsed: false,
      clone() { throw new TypeError('Cannot clone a locked body') },
    }

    expect(cache.setAll([{ routeId: 'parent', value: 1 }, { routeId: 'child', value: locked }], url)).toBe(false)
    expect(cache.size).toBe(0)

    // A clone that can be stored may no longer be cloneable when the cache is read.
    const response = { ...locked, body: { locked: false }, clone: () => locked }
    expect(cache.setAll([{ routeId: 'child', value: response }], url)).toBe(true)
    expect(cache.getAll(['child'], url)).toBeNull()
  })

  test('identifies redirect data results across 301/302/303/307/308, redirect(), and replace()', () => {
    expect(isRedirectDataResult({ type: 'data', result: redirect('/next') })).toBe(true)
    expect(isRedirectDataResult({ type: 'data', result: replace('/next') })).toBe(true)
    for (const status of [301, 302, 303, 307, 308]) {
      expect(isRedirectDataResult({ type: 'data', result: new Response(null, { status, headers: { Location: '/x' } }) })).toBe(true)
    }
    expect(isRedirectDataResult({ type: 'data', result: new Response('ok', { status: 200 }) })).toBe(false)
    expect(isRedirectDataResult({ type: 'data', result: { status: 302 } })).toBe(false)
  })
})

describe('exact data-strategy eligibility gate table', () => {
  const initiators: PopCacheGateArgs['unstable_initiator'][] = ['initialization', 'navigation', 'fetcher', 'revalidation', 'static']
  const navTypes: PopCacheGateArgs['unstable_navigationType'][] = ['POP', 'PUSH', 'REPLACE', null]
  const methods = ['GET', 'POST', 'PUT', 'PATCH', 'DELETE']
  const fetcherKeys: (string | null)[] = [null, 'f1']
  const bypassFlags = [false, true]

  test('exhaustive matrix for read, populate, and mutation clear', () => {
    for (const unstable_initiator of initiators) {
      for (const unstable_navigationType of navTypes) {
        for (const method of methods) {
          for (const fetcherKey of fetcherKeys) {
            for (const bypassActive of bypassFlags) {
              const args: PopCacheGateArgs = {
                unstable_initiator,
                unstable_navigationType,
                fetcherKey,
                request: { method },
              }
              const expectedClear = method !== 'GET'
              const expectedRead = !bypassActive
                && method === 'GET'
                && unstable_initiator === 'navigation'
                && unstable_navigationType === 'POP'
                && fetcherKey === null
              const expectedPopulate = !bypassActive
                && method === 'GET'
                && unstable_initiator === 'navigation'
                && (unstable_navigationType === 'PUSH' || unstable_navigationType === 'REPLACE' || unstable_navigationType === 'POP')
                && fetcherKey === null

              expect(shouldClearPopCache(args)).toBe(expectedClear)
              expect(canReadPopCache(args, bypassActive)).toBe(expectedRead)
              expect(canPopulatePopCache(args, bypassActive)).toBe(expectedPopulate)
            }
          }
        }
      }
    }
  })
})

describe('dataStrategy composition and exclusion rules', () => {
  test('uses match.resolve(handlerOverride) on hit and match.resolve() on miss', async () => {
    const controller = createPopCacheController()
    const pushMatch = makeMockMatch('/board', {
      onResolve: async () => ({ type: 'data', result: { version: 1 } }),
    })
    const pushRes = await controller.dataStrategy(makeStrategyArgs({
      url: 'http://localhost/board',
      unstable_initiator: 'navigation',
      unstable_navigationType: 'PUSH',
      matches: [pushMatch.match],
    }))
    expect(pushRes['/board']).toEqual({ type: 'data', result: { version: 1 } })
    expect(pushMatch.calls).toEqual([{ hadOverride: false }])
    expect(controller.cache.size).toBe(1)

    // Eligible POP must call match.resolve(handlerOverride), not bypass resolve().
    const popMatch = makeMockMatch('/board')
    const popRes = await controller.dataStrategy(makeStrategyArgs({
      url: 'http://localhost/board#anchor',
      unstable_initiator: 'navigation',
      unstable_navigationType: 'POP',
      matches: [popMatch.match],
    }))
    expect(popRes['/board']).toEqual({ type: 'data', result: { version: 1 } })
    expect(popMatch.calls).toEqual([{ hadOverride: true }])
  })

  test('all-or-cold: partial miss calls match.resolve() without override for every match', async () => {
    const controller = createPopCacheController()
    controller.cache.setAll([{ routeId: 'parent', value: 'cached-parent' }], 'http://localhost/parent/child')
    const parent = makeMockMatch('parent', {
      onResolve: async () => ({ type: 'data', result: 'fresh-parent' }),
    })
    const child = makeMockMatch('child', {
      onResolve: async () => ({ type: 'data', result: 'fresh-child' }),
    })
    const res = await controller.dataStrategy(makeStrategyArgs({
      url: 'http://localhost/parent/child',
      unstable_initiator: 'navigation',
      unstable_navigationType: 'POP',
      matches: [parent.match, child.match],
    }))
    expect(parent.calls).toEqual([{ hadOverride: false }])
    expect(child.calls).toEqual([{ hadOverride: false }])
    expect(res).toEqual({
      parent: { type: 'data', result: 'fresh-parent' },
      child: { type: 'data', result: 'fresh-child' },
    })
    // Now both succeeded -> both populated -> next POP hits both with overrides.
    const parent2 = makeMockMatch('parent')
    const child2 = makeMockMatch('child')
    const res2 = await controller.dataStrategy(makeStrategyArgs({
      url: 'http://localhost/parent/child',
      unstable_initiator: 'navigation',
      unstable_navigationType: 'POP',
      matches: [parent2.match, child2.match],
    }))
    expect(parent2.calls).toEqual([{ hadOverride: true }])
    expect(child2.calls).toEqual([{ hadOverride: true }])
    expect(res2).toEqual({
      parent: { type: 'data', result: 'fresh-parent' },
      child: { type: 'data', result: 'fresh-child' },
    })
  })

  test('never populates on initialization, fetcher, revalidation, redirects, errors, partial errors, or aborts', async () => {
    const controller = createPopCacheController()

    // Initialization
    await controller.dataStrategy(makeStrategyArgs({
      url: 'http://localhost/init',
      unstable_initiator: 'initialization',
      unstable_navigationType: null,
      matches: [makeMockMatch('/init').match],
    }))
    // Fetcher GET during navigation
    await controller.dataStrategy(makeStrategyArgs({
      url: 'http://localhost/fetch',
      unstable_initiator: 'navigation',
      unstable_navigationType: 'PUSH',
      fetcherKey: 'f1',
      matches: [makeMockMatch('/fetch').match],
    }))
    // Revalidation
    await controller.dataStrategy(makeStrategyArgs({
      url: 'http://localhost/reval',
      unstable_initiator: 'revalidation',
      unstable_navigationType: null,
      matches: [makeMockMatch('/reval').match],
    }))
    // Redirect
    await controller.dataStrategy(makeStrategyArgs({
      url: 'http://localhost/redir',
      unstable_initiator: 'navigation',
      unstable_navigationType: 'PUSH',
      matches: [makeMockMatch('/redir', { onResolve: async () => ({ type: 'data', result: replace('/target') }) }).match],
    }))
    // Error
    await controller.dataStrategy(makeStrategyArgs({
      url: 'http://localhost/err',
      unstable_initiator: 'navigation',
      unstable_navigationType: 'PUSH',
      matches: [makeMockMatch('/err', { onResolve: async () => ({ type: 'error', result: new Error('boom') }) }).match],
    }))
    // Partial error (parent ok, child error)
    await controller.dataStrategy(makeStrategyArgs({
      url: 'http://localhost/partial',
      unstable_initiator: 'navigation',
      unstable_navigationType: 'PUSH',
      matches: [
        makeMockMatch('p', { onResolve: async () => ({ type: 'data', result: 'ok' }) }).match,
        makeMockMatch('c', { onResolve: async () => ({ type: 'error', result: new Error('child fail') }) }).match,
      ],
    }))
    // Aborted signal
    const ac = new AbortController()
    await controller.dataStrategy(makeStrategyArgs({
      url: 'http://localhost/abort',
      signal: ac.signal,
      unstable_initiator: 'navigation',
      unstable_navigationType: 'PUSH',
      matches: [makeMockMatch('/abort', {
        onResolve: async () => {
          ac.abort()
          return { type: 'data', result: 'stale-aborted' }
        },
      }).match],
    }))

    expect(controller.cache.size).toBe(0)
  })

  test('clears entire cache BEFORE delegating any mutation/action (even on error or redirect)', async () => {
    const controller = createPopCacheController()
    controller.cache.setAll([{ routeId: '/board', value: { v: 1 } }], 'http://localhost/board')
    expect(controller.cache.size).toBe(1)

    let sizeInsideAction = -1
    const actionMatch = makeMockMatch('/board', {
      onResolve: async () => {
        sizeInsideAction = controller.cache.size
        return { type: 'error', result: new Error('action failed') }
      },
    })
    await controller.dataStrategy(makeStrategyArgs({
      url: 'http://localhost/board',
      method: 'POST',
      unstable_initiator: 'navigation',
      unstable_navigationType: 'PUSH',
      matches: [actionMatch.match],
    }))
    expect(sizeInsideAction).toBe(0)
    expect(controller.cache.size).toBe(0)

    // Fetcher DELETE also clears before execution
    controller.cache.setAll([{ routeId: '/board', value: { v: 2 } }], 'http://localhost/board')
    let sizeInsideFetcher = -1
    const fetcherMatch = makeMockMatch('/board', {
      onResolve: async () => {
        sizeInsideFetcher = controller.cache.size
        return { type: 'data', result: redirect('/board') }
      },
    })
    await controller.dataStrategy(makeStrategyArgs({
      url: 'http://localhost/board',
      method: 'DELETE',
      unstable_initiator: 'fetcher',
      unstable_navigationType: null,
      fetcherKey: 'f-del',
      matches: [fetcherMatch.match],
    }))
    expect(sizeInsideFetcher).toBe(0)
    expect(controller.cache.size).toBe(0)
  })
})

describe('React Router 8.5.3 createMemoryRouter integration', () => {
  test('resolves lazy route via match.resolve(handlerOverride), commits cached POP, and schedules exactly one bypassed revalidation without looping', async () => {
    const controller = createPopCacheController()
    let lazyCalls = 0
    let boardCalls = 0
    let boardVersion = 0
    let gate: ReturnType<typeof makeDeferred<void>> | null = null

    const router = createMemoryRouter([
      { id: 'home', path: '/', loader: () => ({ page: 'home' }) },
      {
        id: 'board',
        path: '/board',
        lazy: async () => {
          lazyCalls += 1
          return {
            loader: async () => {
              boardCalls += 1
              if (gate) await gate.promise
              boardVersion += 1
              return { version: boardVersion }
            },
          }
        },
      },
    ], {
      initialEntries: ['/'],
      dataStrategy: controller.dataStrategy,
    })
    const detach = controller.attachRouter(router)
    try {
      await router.initialize()
      // Initialization of '/' must NOT populate cache.
      expect(controller.cache.size).toBe(0)

      // PUSH to lazy /board resolves lazy module, runs loader once (v1), populates cache.
      await router.navigate('/board')
      expect(lazyCalls).toBe(1)
      expect(boardCalls).toBe(1)
      expect(router.state.loaderData.board).toEqual({ version: 1 })
      expect(controller.cache.size).toBe(1)

      // PUSH back to '/'
      await router.navigate('/')
      expect(router.state.location.pathname).toBe('/')

      // Hold the post-commit revalidation so we can observe commit BEFORE revalidation finishes.
      gate = makeDeferred<void>()
      const observedBoardCommits: { revalidation: string; data: unknown; boardCallsAtCommit: number }[] = []
      const unsub = router.subscribe((state) => {
        if (state.location.pathname === '/board' && state.navigation.state === 'idle' && state.revalidation === 'idle') {
          observedBoardCommits.push({
            revalidation: state.revalidation,
            data: state.loaderData.board,
            boardCallsAtCommit: boardCalls,
          })
        }
      })

      // POP back to /board: commits cached v1 before loader resolves, then triggers 1 bypassed revalidation.
      await assertCachedPopBeforeLoaderRelease(router, '/board', gate, () => {
        expect(router.state.loaderData.board).toEqual({ version: 1 })
        expect(observedBoardCommits[0]).toEqual({ revalidation: 'idle', data: { version: 1 }, boardCallsAtCommit: 1 })
      })
      gate = null
      await waitUntilIdle(router, () => (router.state.loaderData.board as { version?: number } | undefined)?.version === 2)
      expect(boardCalls).toBe(2)
      expect(router.state.loaderData.board).toEqual({ version: 2 })

      // Extra tick proves zero revalidation loop.
      await new Promise((r) => setTimeout(r, 20))
      expect(boardCalls).toBe(2)

      // Revalidation did NOT overwrite POP cache (remains last-known navigation data v1).
      expect(controller.cache.getAll(['board'], 'http://localhost/board')).toEqual([{ version: 1 }])
      unsub()
    } finally {
      detach()
      router.dispose()
    }
  }, HELD_POP_TEST_TIMEOUT)

  test('resolves an unloaded lazy route through match.resolve(handlerOverride) on pre-warmed POP', async () => {
    const controller = createPopCacheController()
    let lazyResolved = false
    let loaderInvocations = 0
    const gate = makeDeferred<void>()

    // Pre-populate cache entry for '/lazy' before lazy chunk has ever been loaded.
    controller.cache.setAll([{ routeId: 'lazy', value: { cached: true } }], 'http://localhost/lazy')

    const router = createMemoryRouter([
      { id: 'a', path: '/a', loader: () => ({ a: 1 }) },
      {
        id: 'lazy',
        path: '/lazy',
        lazy: async () => {
          lazyResolved = true
          return {
            loader: async () => {
              loaderInvocations += 1
              await gate.promise
              return { cached: false, fresh: true }
            },
          }
        },
      },
    ], {
      initialEntries: ['/lazy', '/a'],
      initialIndex: 1,
      dataStrategy: controller.dataStrategy,
    })
    const detach = controller.attachRouter(router)
    try {
      await router.initialize()
      expect(lazyResolved).toBe(false)
      let invocationsAtCommit = -1
      const unsub = router.subscribe((state) => {
        if (state.location.pathname === '/lazy' && state.navigation.state === 'idle' && state.revalidation === 'idle' && invocationsAtCommit === -1) {
          invocationsAtCommit = loaderInvocations
        }
      })

      await assertCachedPopBeforeLoaderRelease(router, '/lazy', gate, () => {
        expect(lazyResolved).toBe(true)
        expect(router.state.loaderData.lazy).toEqual({ cached: true })
        expect(invocationsAtCommit).toBe(0) // Cache override ran instead of real loader on commit.
      })
      await waitUntilIdle(router, () => (router.state.loaderData.lazy as { fresh?: boolean } | undefined)?.fresh === true)
      expect(loaderInvocations).toBe(1) // Exactly one post-commit revalidation ran the real loader.
      expect(router.state.loaderData.lazy).toEqual({ cached: false, fresh: true })
      unsub()
    } finally {
      detach()
      router.dispose()
    }
  }, HELD_POP_TEST_TIMEOUT)

  test('revalidation error follows normal router error state and leaves cache unmodified', async () => {
    const controller = createPopCacheController()
    let shouldFail = false
    let calls = 0
    let gate: ReturnType<typeof makeDeferred<void>> | null = null

    const router = createMemoryRouter([
      { id: 'home', path: '/', loader: () => 'home' },
      {
        id: 'board',
        path: '/board',
        ErrorBoundary: () => null,
        loader: async () => {
          calls += 1
          if (gate) await gate.promise
          if (shouldFail) throw new Error('revalidation boom')
          return { items: [`v${calls}`] }
        },
      },
    ], {
      initialEntries: ['/'],
      dataStrategy: controller.dataStrategy,
    })
    const detach = controller.attachRouter(router)
    try {
      await router.initialize()
      await router.navigate('/board') // PUSH populates cache with v1
      expect(router.state.loaderData.board).toEqual({ items: ['v1'] })
      await router.navigate('/')

      shouldFail = true
      gate = makeDeferred<void>()
      await assertCachedPopBeforeLoaderRelease(router, '/board', gate, () => {
        expect(router.state.loaderData.board).toEqual({ items: ['v1'] })
        expect(router.state.errors).toBeNull()
      })
      gate = null
      await waitUntilIdle(router, () => router.state.errors?.board instanceof Error)
      expect(calls).toBe(2)
      expect(router.state.errors?.board).toBeInstanceOf(Error)
      expect((router.state.errors?.board as Error).message).toBe('revalidation boom')
      // Cache still holds unmodified v1 (not error, not cleared).
      expect(controller.cache.getAll(['board'], 'http://localhost/board')).toEqual([{ items: ['v1'] }])
    } finally {
      detach()
      router.dispose()
    }
  }, HELD_POP_TEST_TIMEOUT)

  test('route action and fetcher mutations clear POP cache so subsequent POP is cold', async () => {
    const controller = createPopCacheController()
    let loads = 0
    const router = createMemoryRouter([
      { id: 'home', path: '/', loader: () => 'home' },
      { id: 'other', path: '/other', loader: () => ({ other: true }) },
      {
        id: 'board',
        path: '/board',
        loader: async () => ({ load: ++loads }),
        action: async () => ({ saved: true }),
      },
    ], {
      initialEntries: ['/'],
      dataStrategy: controller.dataStrategy,
    })
    const detach = controller.attachRouter(router)
    try {
      await router.initialize()
      await router.navigate('/other')
      await router.navigate('/board') // load 1 -> cached alongside /other
      expect(controller.cache.getAll(['other'], 'http://localhost/other')).toEqual([{ other: true }])
      expect(controller.cache.getAll(['board'], 'http://localhost/board')).toEqual([{ load: 1 }])

      // Route POST action on /board clears prior cached routes (/other).
      await router.navigate('/board', { formMethod: 'post', formData: new FormData() })
      expect(controller.cache.getAll(['other'], 'http://localhost/other')).toBeNull()

      await router.navigate('/')
      // Fetcher POST mutation clears cache completely (revalidation does not repopulate).
      await router.fetch('mut', 'board', '/board', { formMethod: 'post', formData: new FormData() })
      expect(controller.cache.size).toBe(0)

      const beforePop = loads
      await router.navigate(-1) // Cold POP to /board (cache was cleared by mutation)
      expect(loads).toBe(beforePop + 1)
      // Cold POP must NOT trigger a second post-commit revalidation.
      await new Promise((r) => setTimeout(r, 20))
      expect(loads).toBe(beforePop + 1)
    } finally {
      detach()
      router.dispose()
    }
  })

  test('shouldRevalidate() returning false on POP skips cache hit and schedules no revalidation', async () => {
    const controller = createPopCacheController()
    let loads = 0
    const router = createMemoryRouter([
      { id: 'home', path: '/', loader: () => 'home' },
      {
        id: 'tasks',
        path: '/tasks',
        loader: async () => ({ load: ++loads }),
        shouldRevalidate: ({ currentUrl, nextUrl, defaultShouldRevalidate }) => {
          if (currentUrl.pathname === '/tasks' && nextUrl.pathname === '/tasks') return false
          return defaultShouldRevalidate
        },
      },
    ], {
      initialEntries: ['/'],
      dataStrategy: controller.dataStrategy,
    })
    const detach = controller.attachRouter(router)
    try {
      await router.initialize()
      await router.navigate('/tasks?id=1') // load 1 -> cached
      await router.navigate('/tasks?id=2') // shouldRevalidate false -> still load 1
      expect(loads).toBe(1)

      await router.navigate(-1) // POP back to /tasks?id=1 -> shouldRevalidate false -> loading = []
      await new Promise((r) => setTimeout(r, 20))
      expect(loads).toBe(1) // Must NOT have triggered router.revalidate()!
    } finally {
      detach()
      router.dispose()
    }
  })

  test('superseded cached POP before scheduled microtask does not revalidate the old location', async () => {
    const queued: (() => void)[] = []
    const controller = createPopCacheController({ scheduleMicrotask: (fn) => queued.push(fn) })
    let boardCalls = 0
    const router = createMemoryRouter([
      { id: 'home', path: '/', loader: () => 'home' },
      { id: 'board', path: '/board', loader: async () => ({ n: ++boardCalls }) },
    ], {
      initialEntries: ['/'],
      dataStrategy: controller.dataStrategy,
    })
    const detach = controller.attachRouter(router)
    try {
      await router.initialize()
      await router.navigate('/board') // boardCalls = 1 -> cached
      await router.navigate('/')
      await router.navigate(-1) // cached POP to /board -> schedules 1 microtask
      expect(queued).toHaveLength(1)
      expect(boardCalls).toBe(1)

      // Navigate away BEFORE the scheduled microtask runs.
      await router.navigate('/')
      queued.shift()!()
      await new Promise((r) => setTimeout(r, 20))
      expect(boardCalls).toBe(1) // Superseded revalidation was skipped.
    } finally {
      detach()
      router.dispose()
    }
  })
})
