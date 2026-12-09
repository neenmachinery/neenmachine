import { focusManager, QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query'
import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { createBrowserRouter, isRouteErrorResponse, Link, matchPath, Outlet, useLocation, useNavigation, useRouteError } from 'react-router'
import { RouterProvider } from 'react-router/dom'
import { AppShell, Caps } from './AppShell'
import { dashboardQuery } from './pages/dashboardQuery'
import { lazyRoute } from './intentPrefetch'
import { type Shape, SkeletonPage } from './Skeleton'
import { shortcuts } from './shortcuts'
import { type IconName, PageState, watchInputKind } from './ui'
import './style.css'
import './primitives.css'

// `icon` is optional so a page that `bin/nm new` appends compiles; it shows the generic page icon until one is picked.
type Page = { path: string; name: string; icon?: IconName; lazy: () => Promise<object>; shape?: Shape }

// Each page module exports `Component` and an optional `loader`. `bin/nm new` appends here.
const home: Page = { path: '/', name: 'home', icon: 'home', shape: 'home', lazy: () => import('./pages/dashboard') }
const pages: Page[] = [
  { path: '/activity', name: 'activity', icon: 'activity', lazy: () => import('./pages/activity') },
  { path: '/artifacts', name: 'artifacts', icon: 'artifacts', shape: 'finder', lazy: () => import('./pages/artifacts') },
  { path: '/board', name: 'board', icon: 'board', lazy: () => import('./pages/boards') },
  { path: '/pages', name: 'pages', icon: 'pages', lazy: () => import('./pages/pages') },
  { path: '/relay', name: 'relay', icon: 'relay', shape: 'chat', lazy: () => import('./pages/relay') },
  { path: '/tasks', name: 'tasks', icon: 'tasks', shape: 'tasks', lazy: () => import('./pages/tasks') },
]

// Detail routes: pages that are not in the nav.
const details: Page[] = [
  { path: '/artifacts/:id', name: 'artifacts', lazy: () => import('./pages/artifact') },
  { path: '/board/trash', name: 'board trash', lazy: () => import('./pages/boardTrash') },
  { path: '/board/:id', name: 'board', lazy: () => import('./pages/board') },
  { path: '/pages/:id', name: 'pages', lazy: () => import('./pages/pageReader') },
]

const nav = [home, ...pages].map(register)
const routes = [...nav, ...details.map(register)]

function register({ path, name, icon = 'page', shape = 'list-detail', lazy }: Page) {
  return { path, name, icon, shape, ...lazyRoute(lazy) }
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

const router = createBrowserRouter([
  {
    Component: Layout,
    children: [
      ...routes.map(({ path, name, shape, load }) => ({
        id: path, path, lazy: load,
        HydrateFallback: function RouteSkeleton() {
          return <SkeletonPage name={name} shape={shape} search={useLocation().search} />
        },
        ErrorBoundary: () => <Unavailable name={name} shape={shape} />,
      })),
      { path: '*', Component: NotFound },
    ],
  },
])

// A slow hop shows its skeleton after a beat, then keeps it for a minimum so it does not read as a flicker.
const pendingDelay = 150
const pendingMin = 300

function Layout() {
  const { pathname, search } = useLocation()
  const next = useNavigation().location
  const home = pathname === '/'
  const target = next && next.pathname !== pathname ? routes.find(({ path }) => matchPath(path, next.pathname)) : undefined
  // A fast or cached hop keeps the current page until the next one is ready; a slow one shows its skeleton after a beat.
  // The beat starts once per pending stretch: a newer navigation keeps the shown skeleton until the router is idle.
  // Once shown, the skeleton stays at least `pendingMin`; past commit it stands for the page it hides.
  const navigating = target !== undefined
  const [late, setLate] = useState(false)
  // Timed from the skeleton's first frame, not the timer: a busy main thread (a cold page chunk) can paint it well after.
  const shownAt = useRef(0)
  useLayoutEffect(() => {
    if (!late) return
    shownAt.current = performance.now()
    const frame = requestAnimationFrame(() => { shownAt.current = performance.now() })
    return () => cancelAnimationFrame(frame)
  }, [late])
  useEffect(() => {
    if (navigating) {
      if (late) return
      const timer = setTimeout(() => setLate(true), pendingDelay)
      return () => clearTimeout(timer)
    }
    if (!late) return
    const timer = setTimeout(() => setLate(false), shownAt.current + pendingMin - performance.now())
    return () => clearTimeout(timer)
  }, [navigating, late])
  const shown = target ?? routes.find(({ path }) => matchPath(path, pathname))
  // Share Home's snapshot without keeping its request alive on other routes.
  const { data } = useQuery({ ...dashboardQuery, subscribed: home, select: (snapshot) => snapshot.revision })
  return <AppShell pages={nav} revision={home ? data : undefined}>
    <Outlet />
    {late && shown && <SkeletonPage pending name={shown.name} shape={shown.shape} search={target ? next!.search : search} />}
  </AppShell>
}

// The page keeps its title. A full reload, not a revalidation: it also recovers a page whose code changed in a deploy.
function Unavailable({ name, shape }: { name: string; shape: Shape }) {
  const { search } = useLocation()
  const error = useRouteError()
  const message = isRouteErrorResponse(error) && typeof error.data === 'string'
    ? error.data : 'cannot reach this service. check the connection, then retry.'
  const retry = <a className="button" href="">retry</a>
  if (!navigator.onLine) return <SkeletonPage name={name} shape={shape} search={search} status="" actions={retry}
    error={<p className="list-note" role="alert">{message}</p>} />
  return <PageState title={name} role="alert" message={message} action={retry} />
}

function NotFound() {
  return <PageState title="not found" message={<>there is no page at this address.<span className="key-hint"> press{' '}
    <Caps shortcut={shortcuts.everywhere.palette} /> to find one.</span></>} action={<Link className="button" to="/">go to home</Link>} />
}

watchInputKind()
createRoot(document.getElementById('root')!).render(
  <QueryClientProvider client={queryClient}><RouterProvider router={router} /></QueryClientProvider>,
)

if (import.meta.env.PROD && 'serviceWorker' in navigator) {
  void navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(() => {})
}
