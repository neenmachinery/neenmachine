import { createRoot } from 'react-dom/client'
import { createBrowserRouter, Link } from 'react-router'
import { RouterProvider } from 'react-router/dom'
import { Dashboard, loadDashboard } from './Dashboard'
import './style.css'

const router = createBrowserRouter([
  { path: '/', Component: Dashboard, loader: loadDashboard, HydrateFallback: Loading, ErrorBoundary: Unavailable },
  { path: '*', Component: NotFound },
])

function Loading() {
  return <main><h1>services</h1><p role="status">checking services…</p></main>
}

function Unavailable() {
  return <main><h1>services</h1><p role="alert">cannot reach the dashboard. check the connection and <a href="/">retry</a>.</p></main>
}

function NotFound() {
  return <main><h1>page not found</h1><Link to="/">back to neenmachine</Link></main>
}

createRoot(document.getElementById('root')!).render(<RouterProvider router={router} />)

if (import.meta.env.PROD && 'serviceWorker' in navigator) {
  void navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(() => {})
}
