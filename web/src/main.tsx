import { focusManager, QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query'
import { createRoot } from 'react-dom/client'
import { createBrowserRouter, isRouteErrorResponse, Link, useMatch, useRouteError } from 'react-router'
import { RouterProvider } from 'react-router/dom'
import { AppShell, Caps } from './AppShell'
import { dashboardQuery } from './pages/dashboardQuery'
import { shortcuts } from './shortcuts'
import { PageState } from './ui'
import './style.css'
import './primitives.css'

type Page = { path: string; name: string; lazy: () => Promise<object> }

// Each page module exports `Component` and an optional `loader`. `bin/nm new` appends here.
const pages: Page[] = [
  { path: '/activity', name: 'activity', lazy: () => import('./pages/activity') },
  { path: '/artifacts', name: 'artifacts', lazy: () => import('./pages/artifacts') },
  { path: '/board', name: 'board', lazy: () => import('./pages/boards') },
  { path: '/hello', name: 'hello', lazy: () => import('./pages/hello') },
  { path: '/pages', name: 'pages', lazy: () => import('./pages/pages') },
  { path: '/relay', name: 'relay', lazy: () => import('./pages/relay') },
  { path: '/tasks', name: 'tasks', lazy: () => import('./pages/tasks') },
]

// Detail routes: pages that are not in the nav.
const details = [
  { path: '/artifacts/:id', name: 'artifacts', lazy: () => import('./pages/artifact') },
  { path: '/board/:id', name: 'board', lazy: () => import('./pages/board') },
]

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
      ...[{ path: '/', name: 'home', lazy: () => import('./pages/dashboard') }, ...pages, ...details].map(({ path, name, lazy }) => (
        { id: path, path, lazy, HydrateFallback: () => <Loading name={name} />, ErrorBoundary: () => <Unavailable name={name} /> }
      )),
      { path: '*', Component: NotFound },
    ],
  },
])

function Layout() {
  const home = useMatch('/') !== null
  // Share Home's snapshot without keeping its request alive on other routes.
  const { data } = useQuery({ ...dashboardQuery, subscribed: home, select: (snapshot) => snapshot.revision })
  return <AppShell pages={pages} revision={home ? data : undefined} />
}

function Loading({ name }: { name: string }) {
  return <PageState title={name} role="status" message="loading…" />
}

// The page keeps its title. A full reload, not a revalidation: it also recovers a page whose code changed in a deploy.
function Unavailable({ name }: { name: string }) {
  const error = useRouteError()
  const message = isRouteErrorResponse(error) && typeof error.data === 'string'
    ? error.data : 'cannot reach this service. check the connection, then retry.'
  return <PageState title={name} role="alert" message={message}
    action={<a className="button" href="">retry</a>} />
}

function NotFound() {
  return <PageState title="not found" message={<>there is no page at this address.<span className="key-hint"> press{' '}
    <Caps shortcut={shortcuts.everywhere.palette} /> to find one.</span></>} action={<Link className="button" to="/">go to home</Link>} />
}

createRoot(document.getElementById('root')!).render(
  <QueryClientProvider client={queryClient}><RouterProvider router={router} /></QueryClientProvider>,
)

if (import.meta.env.PROD && 'serviceWorker' in navigator) {
  void navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(() => {})
}
