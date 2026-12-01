import { createRoot } from 'react-dom/client'
import { createBrowserRouter, Link, NavLink, Outlet, useRouteLoaderData } from 'react-router'
import { RouterProvider } from 'react-router/dom'
import './style.css'

type Page = { path: string; name: string; lazy: () => Promise<object> }

// Each page module exports `Component` and an optional `loader`. `bin/nm new` appends here.
const pages: Page[] = [
  { path: '/tts', name: 'tts', lazy: () => import('./pages/tts') },
  { path: '/hello', name: 'hello', lazy: () => import('./pages/hello') },
  { path: '/artifacts', name: 'artifacts', lazy: () => import('./pages/artifacts') },
  { path: '/activity', name: 'activity', lazy: () => import('./pages/activity') },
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
  return (
    <>
      <header>
        <nav aria-label="pages">
          <NavLink to="/" end viewTransition>neenmachine</NavLink>
          {pages.map(({ path, name }) => <NavLink key={path} to={path} viewTransition>{name}</NavLink>)}
        </nav>
      </header>
      <Outlet />
      {revision && <footer><small title="deployed git revision">deployed <code>{revision}</code></small></footer>}
    </>
  )
}

function Loading() {
  return <main><p className="muted" role="status">loading…</p></main>
}

function Unavailable() {
  return <main><h1>unavailable</h1><p role="alert">cannot reach this service. check the connection and <a href="">retry</a>.</p></main>
}

function NotFound() {
  return <main><title>not found · neenmachine</title><h1 className="muted">page not found</h1><Link to="/">back to neenmachine</Link></main>
}

createRoot(document.getElementById('root')!).render(<RouterProvider router={router} />)

if (import.meta.env.PROD && 'serviceWorker' in navigator) {
  void navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(() => {})
}
