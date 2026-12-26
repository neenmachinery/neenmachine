import './app.css'
import { focusManager, QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query'
import { useEffect, useLayoutEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { createBrowserRouter, type DataStrategyFunction, isRouteErrorResponse, type LoaderFunction, type LoaderFunctionArgs, Link, matchPath, Outlet, useLocation, useRouteError } from 'react-router'
import { RouterProvider } from 'react-router/dom'
import { AppShell, Caps } from './AppShell'
import { dashboardQuery } from './pages/dashboardQuery'
import { lazyRoute } from './intentPrefetch'
import { createPopCacheController } from './popCache'
import { attachRouter, useNavigationIntent } from './urlParams'
import { type Shape, SkeletonPage } from './Skeleton'
import { shortcuts } from './shortcuts'
import { buttonStyle, PageState, Note, watchInputKind } from './ui'

// `data`: the route's loader in a module without the page, for a loader that reads; the router runs it beside the page
// chunk. It gets the app's query client to start a page's first query there.
type RouteData = (args: LoaderFunctionArgs, client: QueryClient) => unknown
type Page = { path: string; name: string; lazy: () => Promise<object>; data?: () => Promise<RouteData>; shape?: Shape }

// Each page module exports `Component` and an optional `loader` that does not read. `bin/nm new` appends here.
const home: Page = { path: '/', name: 'home', shape: 'home', lazy: () => import('./pages/dashboard') }
const pages: Page[] = [
  { path: '/activity', name: 'activity', lazy: () => import('./pages/activity') },
  { path: '/agent', name: 'agent', shape: 'chat', lazy: () => import('./pages/AgentMain'), data: () => import('./pages/agentLoader').then((module) => module.loadAgent) },
  { path: '/artifacts', name: 'artifacts', shape: 'finder', lazy: () => import('./pages/artifacts') },
  { path: '/board', name: 'board', lazy: () => import('./pages/boards'), data: () => import('./pages/boardApi').then((module) => module.loadBoards) },
  { path: '/documents', name: 'documents', lazy: () => import('./pages/documents') },
  { path: '/health', name: 'machine health', lazy: () => import('./pages/machineHealth') },
  { path: '/media', name: 'media', lazy: () => import('./pages/media') },
  { path: '/pages', name: 'pages', lazy: () => import('./pages/pages'), data: () => import('./pages/pagesLibrary').then((module) => module.loadLibrary) },
  { path: '/relay', name: 'relay', shape: 'chat', lazy: () => import('./pages/relay') },
  { path: '/tasks', name: 'tasks', shape: 'tasks', lazy: () => import('./pages/tasks'), data: () => import('./pages/tasksLoader').then((module) => module.loadTasks) },
  { path: '/timeline', name: 'timeline', lazy: () => import('./pages/timeline') },
]

// Detail routes: pages that are not in the nav.
const details: Page[] = [
  { path: '/artifacts/:id', name: 'artifacts', lazy: () => import('./pages/artifact') },
  { path: '/board/trash', name: 'board trash', lazy: () => import('./pages/boardTrash'), data: () => import('./pages/boardApi').then((module) => module.loadTrash) },
  { path: '/board/:id', name: 'board', lazy: () => import('./pages/board') },
  { path: '/pages/:id', name: 'pages', lazy: () => import('./pages/pageReader') },
  { path: '/timeline/profile/:handle', name: 'timeline', lazy: () => import('./pages/timeline').then((module) => ({ Component: module.ProfileComponent })) },
  { path: '/timeline/post/:id', name: 'timeline', lazy: () => import('./pages/timeline').then((module) => ({ Component: module.PostComponent })) },
]

const destinations = [home, ...pages].map(register)
const routes = [...destinations, ...details.map(register)]

function register({ path, name, shape = 'list-detail', lazy, data }: Page) {
  const { load, data: loadData, observe } = lazyRoute(lazy, data)
  const loader: LoaderFunction | undefined = loadData && (async (args) => (await loadData())(args, queryClient))
  return { path, name, shape, load, loader, observe }
}

const queryClient = new QueryClient({ defaultOptions: { queries: { refetchOnWindowFocus: true } } })

// Query's default only listens to visibility; switching windows may leave this tab visible.
focusManager.setEventListener((notify) => {
  const onReturn = () => { if (document.visibilityState === 'visible') notify() }
  window.addEventListener('focus', onReturn)
  document.addEventListener('visibilitychange', onReturn)
  return () => {
    window.removeEventListener('focus', onReturn)
    document.removeEventListener('visibilitychange', onReturn)
  }
})

// A slow hop shows its skeleton after a beat, then keeps it at least a minimum so it does not read as a flicker.
const pendingDelay = 150
const pendingMin = 200

// The shown pending skeleton's first-frame time; `Layout` sets it while the skeleton shows and settles it at 0 when it goes.
let skeletonShown: Promise<number> | undefined

const popCache = createPopCacheController()

// The minimum lives on the data path: a hop whose skeleton showed resolves only once that skeleton had its minimum,
// so the page commits (and restores its scroll and focus) as visible as on a fast hop. A newer hop aborts the wait.
// A hidden tab never holds: it paints no frames, so nothing would end the wait until the tab shows.
// Any custom strategy turns off the router's synchronous commit for hops without a loader; no page relies on it,
// since URL-kept search boxes use `useUrlSearch` (a local box, a debounced URL write).
// shortcut: route middleware is not run; no route has middleware. call it here if one is added.
const dataStrategy: DataStrategyFunction = async (args) => {
  const results = await popCache.dataStrategy(args)
  const { signal } = args.request
  const shown = skeletonShown
  if (shown && document.visibilityState === 'visible') await new Promise<void>((resolve) => {
    let timer: ReturnType<typeof setTimeout> | undefined
    const done = () => {
      clearTimeout(timer)
      signal.removeEventListener('abort', done)
      document.removeEventListener('visibilitychange', done)
      resolve()
    }
    signal.addEventListener('abort', done)
    // The only change from visible is to hidden.
    document.addEventListener('visibilitychange', done)
    void shown.then((at) => { if (!signal.aborted) timer = setTimeout(done, at + pendingMin - performance.now()) })
  })
  return results
}

const router = createBrowserRouter([
  {
    Component: Layout,
    children: [
      ...routes.map(({ path, name, shape, load, loader }) => ({
        id: path, path, lazy: load, loader,
        HydrateFallback: function RouteSkeleton() {
          return <SkeletonPage name={name} shape={shape} search={useLocation().search} />
        },
        ErrorBoundary: () => <Unavailable name={name} shape={shape} />,
      })),
      { path: '*', Component: NotFound },
    ],
  },
], { dataStrategy })
attachRouter(router)
popCache.attachRouter(router)

function Layout() {
  const { pathname } = useLocation()
  const intent = useNavigationIntent()
  // Keep the pending target until RouterProvider's transition commits the matching Outlet.
  const next = intent.pending || intent.destination.pathname !== pathname ? intent.destination : undefined
  const home = pathname === '/'
  const target = next && next.pathname !== pathname ? routes.find(({ path }) => matchPath(path, next.pathname)) : undefined
  // A fast or cached hop keeps the current page until the next one is ready; a slow one shows its skeleton after a beat.
  // The beat starts once per pending stretch: a newer navigation keeps the shown skeleton until the router is idle.
  const navigating = target !== undefined
  const [late, setLate] = useState(false)
  useEffect(() => {
    if (!navigating) return
    const timer = setTimeout(() => setLate(true), pendingDelay)
    return () => { clearTimeout(timer); setLate(false) }
  }, [navigating])
  // Timed from the first frame, not the commit: a busy main thread (a cold page chunk) can paint it well after.
  useLayoutEffect(() => {
    if (!late) return
    let painted = (_at: number) => {}
    skeletonShown = new Promise((resolve) => { painted = resolve })
    const frame = requestAnimationFrame(() => painted(performance.now()))
    return () => { cancelAnimationFrame(frame); painted(0); skeletonShown = undefined }
  }, [late])
  // Share Home's snapshot without keeping its request alive on other routes.
  const { data } = useQuery({ ...dashboardQuery, subscribed: home, select: (snapshot) => snapshot.revision })
  return <AppShell pages={destinations} revision={home ? data : undefined}>
    <Outlet />
    {late && next && target && <SkeletonPage pending name={target.name} shape={target.shape} search={next.search} />}
  </AppShell>
}

// The page keeps its title. A full reload, not a revalidation: it also recovers a page whose code changed in a deploy.
function Unavailable({ name, shape }: { name: string; shape: Shape }) {
  const { search } = useLocation()
  const error = useRouteError()
  const message = isRouteErrorResponse(error) && typeof error.data === 'string'
    ? error.data : 'cannot reach this service. check the connection, then retry.'
  const retry = <a data-primitive="" data-ui="button" className={`${buttonStyle} button min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`} href="">retry</a>
  if (!navigator.onLine) return <SkeletonPage name={name} shape={shape} search={search} status="" actions={retry}
    error={<Note className="m-0!" role="alert">{message}</Note>} />
  return <PageState title={name} role="alert" message={message} action={retry} />
}

function NotFound() {
  return <PageState title="not found" message={<>there is no page at this address.<span className="key-hint pointer-coarse:hidden"> press{' '}
    <Caps shortcut={shortcuts.everywhere.palette} /> to find one.</span></>} action={<Link data-primitive="" data-ui="button" className={`${buttonStyle} button min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`} to="/">go to home</Link>} />
}

// The first paint waits a beat for the first route: a warm load (its chunks cached) then paints the page at once,
// not its skeleton for a frame or two first. A cold load paints the skeleton after the beat.
const firstBeat = 50

watchInputKind()
const root = createRoot(document.getElementById('root')!)
const render = () => root.render(<QueryClientProvider client={queryClient}><RouterProvider router={router} /></QueryClientProvider>)
if (router.state.initialized) render()
else {
  const beat = setTimeout(() => { stop(); render() }, firstBeat)
  const stop = router.subscribe((state) => {
    if (!state.initialized) return
    clearTimeout(beat)
    stop()
    render()
  })
}

if (import.meta.env.PROD && 'serviceWorker' in navigator) {
  void navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(() => {})
}
