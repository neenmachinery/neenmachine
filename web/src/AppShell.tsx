import { type ReactNode, useEffect, useRef, useState } from 'react'
import { NavLink, Outlet, useLocation } from 'react-router'

// 16px line icons, drawn with currentColor so they follow the nav text color.
export const paths: Record<string, string> = {
  home: 'M2.5 7.25 8 2.75l5.5 4.5v6.25h-3.75V10h-3.5v3.5H2.5Z',
  activity: 'M1.75 8.25h2.75l2-5 3 9.5 2-4.5h2.75',
  artifacts: 'M1.75 4.25v8.5h12.5v-7H8l-1.5-1.5Z',
  tts: 'M3 6.5v3M5.5 4.5v7M8 2.5v11M10.5 5v6M13 7v2',
  hello: 'M2.25 3.25h11.5v7.5H7l-3 2.5v-2.5H2.25Z',
  page: 'M3.5 1.75h6l3 3v9.5h-9Z',
  menu: 'M2.5 4.5h11M2.5 8h11M2.5 11.5h11',
  close: 'M4 4l8 8M12 4l-8 8',
}

export function Icon({ name }: { name: string }) {
  return (
    <svg className="icon" viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">
      <path d={paths[name] ?? paths.page} fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  )
}

// The page's slim top bar: the title on the left, the page's actions on the right.
export function PageHeader({ title, children }: { title: ReactNode; children?: ReactNode }) {
  return (
    <header className="page-header">
      <h1>{title}</h1>
      {children && <div className="page-actions">{children}</div>}
    </header>
  )
}

// The frame around every page: a fixed sidebar with the nav, and the page beside it.
// At phone width the sidebar is a top bar whose menu button opens the nav.
export function AppShell({ pages, revision }: { pages: { path: string; name: string }[]; revision?: string }) {
  const [open, setOpen] = useState(false)
  const { pathname } = useLocation()
  useEffect(() => setOpen(false), [pathname])
  const sidebar = useRef<HTMLElement>(null)
  // The open menu is the topmost layer: escape closes it first (capture runs before the list's
  // escape handler, which skips handled keys), and a tap outside the sidebar closes it.
  useEffect(() => {
    if (!open) return
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return
      event.preventDefault()
      setOpen(false)
    }
    const onPointerDown = (event: PointerEvent) => {
      if (!sidebar.current?.contains(event.target as Node)) setOpen(false)
    }
    window.addEventListener('keydown', onKeyDown, true)
    document.addEventListener('pointerdown', onPointerDown)
    return () => {
      window.removeEventListener('keydown', onKeyDown, true)
      document.removeEventListener('pointerdown', onPointerDown)
    }
  }, [open])

  return (
    <div className="app">
      <aside ref={sidebar} className="sidebar">
        <div className="sidebar-top">
          <NavLink to="/" className="brand" viewTransition><span className="brand-mark" aria-hidden="true">n</span>neenmachine</NavLink>
          <button type="button" className="icon-button menu-button" aria-expanded={open} aria-controls="site-nav"
            aria-label={open ? 'close menu' : 'open menu'} onClick={() => setOpen(!open)}>
            <Icon name={open ? 'close' : 'menu'} />
          </button>
        </div>
        <nav id="site-nav" aria-label="pages" className={open ? 'open' : undefined}>
          <NavLink to="/" end viewTransition><Icon name="home" />home</NavLink>
          {pages.map(({ path, name }) => <NavLink key={path} to={path} viewTransition><Icon name={name} />{name}</NavLink>)}
        </nav>
        {revision && <small className="revision" title="deployed git revision">deployed <code>{revision}</code></small>}
      </aside>
      <div className="content">
        <Outlet />
      </div>
    </div>
  )
}
