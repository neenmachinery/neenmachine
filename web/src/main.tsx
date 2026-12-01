import { createRoot } from 'react-dom/client'
import { createBrowserRouter, Link, useRouteLoaderData } from 'react-router'
import { RouterProvider } from 'react-router/dom'
import { AppShell, PageHeader } from './AppShell'
import './style.css'

type Page = { path: string; name: string; lazy: () => Promise<object> }

// Each page module exports `Component` and an optional `loader`. `bin/nm new` appends here.
const pages: Page[] = [
  { path: '/activity', name: 'activity', lazy: () => import('./pages/activity') },
  { path: '/artifacts', name: 'artifacts', lazy: () => import('./pages/artifacts') },
  { path: '/tts', name: 'tts', lazy: () => import('./pages/tts') },
  { path: '/hello', name: 'hello', lazy: () => import('./pages/hello') },
  { path: '/relay', name: 'relay', lazy: () => import('./pages/relay') },
  { path: '/tasks', name: 'tasks', lazy: () => import('./pages/tasks') },
]

// Detail routes: pages that are not in the nav.
const details = [{ path: '/artifacts/:id', lazy: () => import('./pages/artifact') }]

const router = createBrowserRouter([
  {
    Component: Layout,
    children: [
      ...[{ path: '/', lazy: () => import('./pages/dashboard') }, ...pages, ...details].map(({ path, lazy }) => (
        { id: path, path, lazy, HydrateFallback: Loading, ...(path === '/activity' ? {} : { ErrorBoundary: Unavailable }) }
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

function Loading() {
  return <main className="page"><title>neenmachine</title><p className="list-note muted" role="status">loading…</p></main>
}

function Unavailable() {
  return <main className="page"><title>unavailable · neenmachine</title><PageHeader title="unavailable" />
    <div className="page-body"><p role="alert">cannot reach this service. check the connection, then retry.</p>
      <a className="button" href="">retry</a></div></main>
}

function NotFound() {
  return <main className="page"><title>not found · neenmachine</title><PageHeader title="not found" />
    <div className="page-body"><p className="muted">there is no page at this address.</p>
      <Link className="button" to="/">go to home</Link></div></main>
}

createRoot(document.getElementById('root')!).render(<RouterProvider router={router} />)

if (import.meta.env.PROD && 'serviceWorker' in navigator) {
  void navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(() => {})
}
