import { type MouseEvent, type PointerEvent, type ReactNode, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { NavLink, Outlet, useLocation } from 'react-router'
import { Toaster } from './Toast'
import { ignoreHotkey, Menu } from './ui'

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
  sidebar: 'M2.25 2.75h11.5v10.5H2.25ZM6.25 2.75v10.5',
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

// localStorage that may throw (blocked site data): reads give null, writes are skipped.
const stored = (key: string) => {
  try {
    return localStorage.getItem(key)
  } catch {
    return null
  }
}
const store = (key: string, value: string | null) => {
  try {
    if (value === null) localStorage.removeItem(key)
    else localStorage.setItem(key, value)
  } catch {
    // The setting lasts until a reload.
  }
}

// A drag handle on one edge of a resizable column (the sidebar, the preview panel). The width is the
// root CSS variable `--<name>-width`, saved in localStorage; CSS clamps it and places the column.
// It is set in a layout effect, so the first paint already has the saved width. Double-click resets.
// Only this small component re-renders during a drag, not the page beside it.
export function ResizeHandle({ name, label, edge, min, max, column }: {
  name: string
  label: string
  // The column edge the handle sits on: dragging it away from the column makes the column wider.
  edge: 'left' | 'right'
  min: number
  max: () => number
  column: () => HTMLElement | null
}) {
  const key = `nm.${name}-width`
  const [width, setWidth] = useState(() => {
    const saved = Number(stored(key))
    return Number.isFinite(saved) && saved > 0 ? saved : null
  })
  // The CSS default width when nothing is saved, for aria-valuenow.
  const [fallback, setFallback] = useState(0)
  // The pointer x and the width when a drag started; the width follows the pointer's travel from there.
  const dragging = useRef<{ x: number; width: number }>(null)

  useLayoutEffect(() => {
    const root = document.documentElement.style
    if (width) root.setProperty(`--${name}-width`, `${width}px`)
    else {
      root.removeProperty(`--${name}-width`)
      setFallback(shown())
    }
  }, [width])

  // The shown width: CSS clamps the saved one, and the default depends on the window.
  const shown = () => Math.round(column()?.getBoundingClientRect().width ?? width ?? fallback)
  const clamp = (value: number) => Math.round(Math.min(Math.max(value, min), Math.max(max(), min)))
  const save = (value: number | null) => {
    setWidth(value)
    store(key, value ? String(value) : null)
  }
  const sign = edge === 'right' ? 1 : -1
  const end = (event: PointerEvent) => {
    if (!dragging.current) return
    dragging.current = null
    document.documentElement.classList.remove('resizing')
    save(width)
    event.currentTarget.releasePointerCapture?.(event.pointerId)
  }

  return (
    <div className="resize-handle" role="separator" aria-orientation="vertical" aria-label={label} tabIndex={0}
      aria-valuenow={width ?? fallback} aria-valuemin={min} aria-valuemax={Math.round(max()) || undefined}
      title="drag to resize, double-click to reset"
      onPointerDown={(event) => {
        if (event.button !== 0) return
        event.preventDefault()
        dragging.current = { x: event.clientX, width: shown() }
        document.documentElement.classList.add('resizing')
        event.currentTarget.setPointerCapture(event.pointerId)
      }}
      onPointerMove={(event) => {
        const start = dragging.current
        if (start) setWidth(clamp(start.width + (event.clientX - start.x) * sign))
      }}
      onPointerUp={end} onPointerCancel={end} onLostPointerCapture={end}
      onDoubleClick={() => save(null)}
      onKeyDown={(event) => {
        const now = shown()
        const next = { ArrowRight: now + 16 * sign, ArrowLeft: now - 16 * sign, Home: min, End: max() }[event.key]
        if (next === undefined) return
        event.preventDefault()
        save(clamp(next))
      }}
    />
  )
}

const collapsedKey = 'nm.sidebar-collapsed'

// The frame around every page: a sidebar with the nav, and the page beside it. On a desktop the sidebar
// can be resized from its right edge and collapsed to an icon rail (button or `[`).
// At phone width the sidebar is a top bar whose menu button opens the nav.
export function AppShell({ pages, revision }: { pages: { path: string; name: string }[]; revision?: string }) {
  const [open, setOpen] = useState(false)
  const [collapsed, setCollapsed] = useState(() => stored(collapsedKey) === '1')
  const sidebar = useRef<HTMLElement>(null)
  const { pathname } = useLocation()
  useEffect(() => setOpen(false), [pathname])
  // The open menu is the topmost layer: escape closes it first (capture runs before the list's
  // escape handler, which skips handled keys). A tap outside lands on a backdrop that only closes it.
  useEffect(() => {
    if (!open) return
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return
      event.preventDefault()
      setOpen(false)
    }
    window.addEventListener('keydown', onKeyDown, true)
    return () => {
      window.removeEventListener('keydown', onKeyDown, true)
    }
  }, [open])

  const toggle = () => {
    store(collapsedKey, collapsed ? '0' : '1')
    setCollapsed(!collapsed)
  }
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== '[' || ignoreHotkey(event)) return
      event.preventDefault()
      toggle()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  })

  return (
    <div className={collapsed ? 'app collapsed' : 'app'} onMouseOver={fullTextTip}>
      <aside ref={sidebar} className="sidebar">
        {open && <div className="menu-backdrop" aria-hidden="true" onClick={() => setOpen(false)} />}
        <div className="sidebar-top">
          <NavLink to="/" className="brand" viewTransition title={collapsed ? 'neenmachine' : undefined}>
            <span className="brand-mark" aria-hidden="true">n</span><span className="nav-label">neenmachine</span>
          </NavLink>
          <button type="button" className="icon-button menu-button" aria-expanded={open} aria-controls="site-nav"
            aria-label={open ? 'close menu' : 'open menu'} onClick={() => setOpen(!open)}>
            <Icon name={open ? 'close' : 'menu'} />
          </button>
          <button type="button" className="icon-button collapse-button" aria-expanded={!collapsed} aria-controls="site-nav"
            aria-label={collapsed ? 'expand sidebar' : 'collapse sidebar'} title={`${collapsed ? 'expand' : 'collapse'} sidebar ([)`} onClick={toggle}>
            <Icon name="sidebar" />
          </button>
        </div>
        <nav id="site-nav" aria-label="pages" className={open ? 'open' : undefined}>
          <NavLink to="/" end viewTransition title={collapsed ? 'home' : undefined}><Icon name="home" /><span className="nav-label">home</span></NavLink>
          {pages.map(({ path, name }) => (
            <NavLink key={path} to={path} viewTransition title={collapsed ? name : undefined}><Icon name={name} /><span className="nav-label">{name}</span></NavLink>
          ))}
        </nav>
        <div className="sidebar-foot">
          {revision && !collapsed && <small className="revision" title="deployed git revision">deployed <code>{revision}</code></small>}
          <Menu label="keyboard shortcuts (?)" icon="help" hotkey="?">{() => <Shortcuts />}</Menu>
        </div>
        {!collapsed && <ResizeHandle name="sidebar" label="resize sidebar" edge="right" min={180} max={() => 360} column={() => sidebar.current} />}
      </aside>
      <div className="content">
        <Outlet />
      </div>
      <Toaster />
    </div>
  )
}

const shortcuts: [string[], string][] = [
  [['j', 'k'], 'next or previous row (or ↓ ↑)'],
  [['enter'], 'open the selected row'],
  [['esc'], 'close the preview'],
  [['/'], 'search activity'],
  [['backspace'], 'up one folder in artifacts'],
  [['['], 'collapse or expand the sidebar'],
  [['⌘', 'enter'], 'speak, in text to speech'],
  [['?'], 'show these shortcuts'],
]

function Shortcuts() {
  return (
    <>
      <p className="shortcuts-title">keyboard shortcuts</p>
      <dl className="shortcuts">
        {shortcuts.map(([keys, what]) => (
          <div key={what}><dt>{keys.map((key) => <kbd key={key}>{key}</kbd>)}</dt><dd>{what}</dd></div>
        ))}
      </dl>
    </>
  )
}

// A cut-off row title or breadcrumb shows its full text on hover. Checked on hover, so only the
// hovered element is measured.
function fullTextTip(event: MouseEvent) {
  const target = (event.target as Element).closest<HTMLElement>('.row > a, .crumbs a, .crumbs [aria-current]')
  if (!target) return
  const text = target.querySelector<HTMLElement>('.row-title') ?? target
  const clip = target.closest('.crumbs')?.getBoundingClientRect()
  const cut = text.scrollWidth > text.clientWidth || (clip !== undefined && target.getBoundingClientRect().right > clip.right + 1)
  if (cut) target.title = text.textContent ?? ''
  else target.removeAttribute('title')
}
