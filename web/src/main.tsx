import { createRoot } from 'react-dom/client'
import { createBrowserRouter, isRouteErrorResponse, Link, useRouteError, useRouteLoaderData } from 'react-router'
import { RouterProvider } from 'react-router/dom'
import { AppShell, Caps } from './AppShell'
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
  // The dashboard reports the deployed revision; other pages show no revision.
  const revision = (useRouteLoaderData('/') as { revision: string } | undefined)?.revision
  return <AppShell pages={pages} revision={revision} />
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

createRoot(document.getElementById('root')!).render(<RouterProvider router={router} />)

if (import.meta.env.PROD && 'serviceWorker' in navigator) {
  void navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(() => {})
}
