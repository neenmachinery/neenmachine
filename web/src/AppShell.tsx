import { AgentContextOwner } from './AgentContextRef'
import { AgentDock, prefetchAgentDock, PreviewDockSlot, useAgentPanel } from './AgentDock'
import { MainThreadOwner } from './pages/MainThreadOwner'
import { useQuery } from '@tanstack/react-query'
import { Dialog, openDialog } from './Dialog'
import { createPortal } from 'react-dom'
import { Fragment, type FocusEvent as ReactFocusEvent, type MouseEvent, type PointerEvent, type ReactNode, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Link, matchPath, useLocation, useMatch, useNavigate, useNavigationType } from 'react-router'
import { type intentPrefetch, useIntent } from './intentPrefetch'
import { type NavigationIntent, useNavigationIntent, useUrlParams } from './urlParams'
import { ariaKeys, caps, mac, type Shortcut, shortcuts } from './shortcuts'
import { Notices } from './notice'
import { store, stored } from './storage'
import { TooltipGroup } from './choices'
import { closePopups, Combobox, composing, type ChoiceOption, expandedTrigger, focusLanding, Glyph, handledKey, holdsFocus, Icon, IconButton, focusStyle, ignoreHotkey, LinkButton, popupsOpen, Popover, Tooltip, underModal, useDesktop, useFinderColumns } from './ui'

// Where focus lands on a page: the first focusable element in the part the page marks `data-landing` once it is
// ready (the board's canvas editor), else its heading, made focusable; null while the page has neither. Never a
// loading skeleton's.
function pageLanding(region: HTMLElement) {
  const page = 'main:not(.skeleton-page:has([role=status]))'
  const landing = region.querySelector<HTMLElement>(`${page} [data-landing][tabindex], ${page} [data-landing] [tabindex]`)
  if (landing) return landing
  const heading = region.querySelector<HTMLElement>(`${page} h1`)
  if (heading && !heading.hasAttribute('tabindex')) heading.tabIndex = -1
  return heading
}

// A page still loading: a skeleton, a page marked busy, or a landing whose control has not mounted (the board's canvas).
const pageLoading = '.skeleton-page:has([role=status]), main[aria-busy="true"], [data-landing]:not([tabindex]):not(:has([tabindex]))'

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
  useLayoutEffect(() => () => {
    if (dragging.current) document.documentElement.classList.remove('cursor-col-resize', 'select-none')
  }, [])

  const sign = edge === 'right' ? 1 : -1
  const end = (event: PointerEvent) => {
    if (!dragging.current) return
    dragging.current = null
    document.documentElement.classList.remove('cursor-col-resize', 'select-none')
    save(width)
    event.currentTarget.releasePointerCapture?.(event.pointerId)
  }

  return (
    <div className={`absolute inset-y-0 ${edge === 'left' ? '-left-[4px] after:inset-x-[3px]' : 'right-0 after:right-0 after:w-[2px]'} z-[6] w-[8px] cursor-col-resize touch-none focus-visible:focus-indicator after:absolute after:inset-y-0 after:rounded-control after:bg-fg after:opacity-0 after:transition-[opacity] after:duration-[120ms] after:[transition-timing-function:ease] [@media(hover:hover)]:hover:after:opacity-100 [@media(hover:hover)]:hover:after:delay-[150ms] active:after:opacity-100 active:after:delay-0 [@media(max-width:700px)]:hidden ${name === 'panel' ? 'resize-handle [.list-detail>&]:relative [.list-detail>&]:inset-auto [.list-detail>&]:[grid-area:1/1/2/-1] [.list-detail>&]:justify-self-end [.list-detail>&]:self-stretch [.list-detail>&]:z-[4] [.list-detail>&]:mr-[calc(var(--panel-w)-4px)]' : ''}`} role="separator" aria-orientation="vertical" aria-label={label} tabIndex={0}
      aria-valuenow={width ? clamp(width) : fallback} aria-valuemin={min} aria-valuemax={Math.round(max()) || undefined}
      title="drag to resize, double-click to reset"
      onPointerDown={(event) => {
        if (event.button !== 0) return
        event.preventDefault()
        dragging.current = { x: event.clientX, width: shown() }
        document.documentElement.classList.add('cursor-col-resize', 'select-none')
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

type NavPage = { path: string; name: string; observe?: ReturnType<typeof intentPrefetch> }

const navPaths: Record<string, string> = {
  '/': 'm3 10 9-7 9 7v10H3zM9 20v-6h6v6',
  '/activity': 'M3 12h4l3-7 4 14 3-7h4',
  '/agent': 'M6 6h12a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2zM12 3v3m-4 6h1m6 0h1m-7 4h6',
  '/artifacts': 'm12 3 9 5v8l-9 5-9-5V8zm0 9v9m9-13-9 4-9-4',
  '/board': 'M3 4h18v16H3zM9 4v16m6-16v16',
  '/documents': 'M4 5h6l2 2h8v12H4zm5 8h6v4H9zm1.5 0v-1.5a1.5 1.5 0 0 1 3 0V13',
  '/health': 'M4 18V6h16v12zM8 22h8m-4-4v4M7 14l3-4 3 4 4-5',
  '/media': 'M3 6h14v12H3zM17 10l4-2.5v9L17 14',
  '/pages': 'M6 3h9l4 4v14H6zm8 0v5h5M9 12h7m-7 4h7',
  '/relay': 'm3 7 18-3-6 17-4-8-8-6zm8 6 10-9',
  '/tasks': 'M8 5h13M8 12h13M8 19h13M3 5h1m-1 7h1m-1 7h1',
  '/timeline': 'M5 4v16M9 7h10M9 12h7M9 17h10',
}

function ShellIcon({ path }: { path: string }) {
  return <svg className="size-[18px] shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <path d={path} />
  </svg>
}

export const navMatches = (path: string, pathname: string) => Boolean(matchPath({ path, end: path === '/' }, pathname))

export type MenuOpenToken = { token: number; pathname: string }

export function shouldCloseSiteMenu(
  opened: MenuOpenToken | null,
  intent: Pick<NavigationIntent, 'token' | 'destination'>,
  desktop: boolean,
): boolean {
  if (desktop) return true
  if (!opened) return false
  return intent.token !== opened.token && intent.destination.pathname !== opened.pathname
}

function NavItem({ path, name, observe, active, onClick }: NavPage & { active: boolean; onClick?: (event: MouseEvent<HTMLAnchorElement>) => void }) {
  return <Link {...useIntent(observe)} to={path} data-primitive="" data-ui="list-row" aria-current={active ? 'page' : undefined} viewTransition onClick={onClick}
    className={`${focusStyle} flex min-h-[42px] min-w-target-pointer touch-manipulation items-center gap-[11px] px-3 font-mono text-xs text-muted no-underline aria-[current=page]:bg-selected aria-[current=page]:font-medium aria-[current=page]:text-fg forced-colors:aria-[current=page]:underline [@media(hover:hover)_and_(pointer:fine)]:hover:not-aria-[current=page]:bg-hover [@media(max-width:700px)]:min-h-target-coarse pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`}>
    <ShellIcon path={navPaths[path]} />{name}
  </Link>
}

export function AppShell({ pages, revision, children }: { pages: NavPage[]; revision?: string; children: ReactNode }) {
  const [open, setOpen] = useState(false)
  const [palette, setPalette] = useState(false)
  const [sidebarMin] = useState(() => parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--sidebar-min')))
  const desktop = useDesktop()
  const sidebar = useRef<HTMLElement>(null)
  const intent = useNavigationIntent()
  const { pathname, key } = useLocation()
  const menuOpened = useRef<MenuOpenToken | null>(null)
  const setMenuOpen = (next: boolean) => {
    menuOpened.current = next ? { token: intent.token, pathname: intent.destination.pathname } : null
    setOpen(next)
  }
  const onAgentPage = pathname === '/agent'
  const [dock, setDock] = useState(false)
  const dockPanel = useAgentPanel()
  const dockVisible = dock && !onAgentPage
  const dockTrigger = useRef<HTMLButtonElement>(null)
  const [previewDockSlot, setPreviewDockSlot] = useState<HTMLDivElement | null>(null)
  const dockOpener = useRef<HTMLElement>(null)
  const returnDockFocus = () => dockOpener.current?.isConnected && dockOpener.current.getClientRects().length ? dockOpener.current : dockTrigger.current
  const toggleDock = () => {
    if (dockVisible) {
      const target = returnDockFocus()
      if (target) target.focus()
    }
    else {
      const opener = document.activeElement
      dockOpener.current = opener instanceof HTMLElement && opener !== document.body ? opener : dockTrigger.current
      closePopups()
    }
    setDock(!dockVisible)
  }
  useLayoutEffect(() => { if (dockVisible && dockPanel) document.querySelector<HTMLElement>('#agent-dock textarea')?.focus() }, [dockVisible, dockPanel])
  const navigation = useNavigationType()
  const content = useRef<HTMLDivElement>(null)
  const previousPath = useRef<string>(null)
  // The palette's input takes focus as it mounts, before Base UI records the opener, so the shell keeps it.
  const paletteOpener = useRef<Element | null>(null)
  // An open list or menu holds focus in its popup; its trigger is the real opener, and the popup closes first so the
  // palette's first click acts. Only an expanded trigger counts: a tooltip's trigger is marked open too.
  const searchTrigger = useRef<HTMLButtonElement>(null)
  const openPalette = () => {
    const focused = document.activeElement
    // A settled route's passive landing heading didn't open anything; ⌘K invokes the shell's search control.
    // Keep a pending route's landing (and the existing fallback for body focus or a removed opener).
    const atHeading = focused?.matches('main h1[tabindex="-1"]') && content.current?.contains(focused)
      && !content.current.querySelector(pageLoading)
    paletteOpener.current = (popupsOpen() ? document.querySelector(expandedTrigger) : null)
      ?? (atHeading ? searchTrigger.current : focused)
    closePopups()
    setPalette(true)
  }
  // A close without a pick returns focus to the opener, or to the page's landing when the opener is gone. The shell
  // focuses it itself, in a microtask as Base UI does, once the dialog has released the page: Base UI would move focus
  // from a heading that is not tabbable to its first tabbable child (the board's rename button).
  const paletteReturn = () => {
    const opener = paletteOpener.current
    paletteOpener.current = null
    const target = opener instanceof HTMLElement && opener.isConnected && opener !== document.body ? opener : pageLanding(content.current!)
    queueMicrotask(() => { if (target) focusLanding(target) })
  }
  const brandIntent = useIntent(pages[0].observe)
  // The first load and each route change land focus on the page. Back/Forward to a page that restored its own focus
  // (a list's selected row) keeps it. A later landing (the heading a query-backed page mounts, then the board's canvas)
  // takes focus while it is still where the shell put it, or on the body, until focus goes anywhere else (the user's
  // Tab or press on a control, a dialog or a popup), or the user's first key or press once the page is ready. A key or
  // press during the load that leaves focus on the body does not stop it.
  useLayoutEffect(() => {
    const changed = previousPath.current !== pathname
    previousPath.current = pathname
    // Leave search-only navigation to the list/dialog owners.
    if (!changed) return
    const region = content.current!
    const active = document.activeElement
    if (navigation === 'POP' && region.contains(active) && !active!.closest('.route-pending')) return
    let placed = active
    const land = () => {
      const now = document.activeElement
      if (holdsFocus() || (now !== placed && now !== document.body)) return
      const landing = pageLanding(region)
      if (!landing || landing === now) return
      placed = landing
      focusLanding(landing)
    }
    land()
    const observer = new MutationObserver(land)
    observer.observe(region, { childList: true, subtree: true })
    const moved = (event: FocusEvent) => { if (event.target !== placed) stop() }
    const acted = () => { if (!region.querySelector(pageLoading)) stop() }
    const stop = () => {
      observer.disconnect()
      document.removeEventListener('focusin', moved, true)
      document.removeEventListener('pointerdown', acted, true)
      document.removeEventListener('keydown', acted, true)
    }
    document.addEventListener('focusin', moved, true)
    document.addEventListener('pointerdown', acted, true)
    document.addEventListener('keydown', acted, true)
    return stop
  }, [key, navigation, pathname])
  // Close the phone menu on desktop resize or a route navigation started after opening,
  // ignoring settlement of a navigation that was already pending when the menu opened.
  useEffect(() => {
    if (open && shouldCloseSiteMenu(menuOpened.current, intent, desktop)) {
      menuOpened.current = null
      setOpen(false)
    }
  }, [open, intent, desktop])

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      const trigger = document.querySelector<HTMLElement>('[data-shortcuts-trigger]')
      // From inside its own open popover, `?` closes it; other popups keep their keys.
      const own = trigger?.getAttribute('aria-expanded') === 'true'
      if (event.key !== shortcuts.everywhere.help.keys[0] || (own ? handledKey(event) : ignoreHotkey(event))) return
      event.preventDefault()
      trigger?.click()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [])

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (!paletteKey(event)) return
      // Reserve this shortcut before embedded editors and the browser can act on it.
      event.preventDefault()
      event.stopPropagation()
      if (event.repeat || underModal()) return
      openPalette()
    }
    window.addEventListener('keydown', onKeyDown, true)
    return () => window.removeEventListener('keydown', onKeyDown, true)
  }, [])

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (onAgentPage || !shortcuts.everywhere.agent.keys.includes(event.key) || ignoreHotkey(event)) return
      event.preventDefault()
      toggleDock()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  })

  const dockIntent = useIntent(prefetchAgentDock)
  const agentTrigger = !onAgentPage && <Tooltip content="agent dock" shortcut={<Caps shortcut={shortcuts.everywhere.agent} />}>
    <IconButton {...dockIntent} ref={dockTrigger} className="agent-shell-trigger flex-none [@media(max-width:700px)]:size-target-coarse!"
      aria-label="agent dock" aria-expanded={dockVisible} aria-haspopup={dockPanel ? undefined : 'dialog'}
      aria-keyshortcuts={ariaKeys(shortcuts.everywhere.agent)} onClick={(event) => openDialog(event, toggleDock)}>
      <Icon name="agent" />
    </IconButton>
  </Tooltip>

  return (<AgentContextOwner><MainThreadOwner enabled={dockVisible || onAgentPage}>
    <div className={`app grid h-dvh [--shell-sidebar:clamp(var(--sidebar-min),var(--sidebar-width),360px)]
      ${dockVisible && dockPanel
        ? 'grid-cols-[var(--shell-sidebar)_minmax(0,1fr)_clamp(22rem,var(--agent-dock-width,26rem),36rem)]'
        : 'grid-cols-[var(--shell-sidebar)_minmax(0,1fr)]'}
      [@media(max-width:700px)]:grid-cols-[minmax(0,1fr)]
      [@media(max-width:700px)]:[&:not(:has(>_.content_>_main.page-reader))]:grid-rows-[auto_minmax(0,1fr)]
      [@media(max-width:700px)]:has-[>_.content_>_main:is(.page-reader)]:grid-rows-[minmax(0,1fr)]
      [&_[data-full-text]:focus-visible]:relative [&_[data-full-text]:focus-visible]:overflow-visible [&_[data-full-text]:focus-visible]:z-10
      [&_[data-full-text]:focus-visible]:after:absolute [&_[data-full-text]:focus-visible]:after:top-full [&_[data-full-text]:focus-visible]:after:left-0
      [&_[data-full-text]:focus-visible]:after:max-w-[min(28rem,calc(100vw-2rem))] [&_[data-full-text]:focus-visible]:after:min-w-full
      [&_[data-full-text]:focus-visible]:after:wrap-anywhere [&_[data-full-text]:focus-visible]:after:whitespace-normal
      [&_[data-full-text]:focus-visible]:after:border [&_[data-full-text]:focus-visible]:after:border-line-control [&_[data-full-text]:focus-visible]:after:bg-canvas
      [&_[data-full-text]:focus-visible]:after:px-2 [&_[data-full-text]:focus-visible]:after:py-1 [&_[data-full-text]:focus-visible]:after:text-xs
      [&_[data-full-text]:focus-visible]:after:font-normal [&_[data-full-text]:focus-visible]:after:text-fg [&_[data-full-text]:focus-visible]:after:shadow-pop
      [&_[data-full-text]:focus-visible]:after:content-[attr(data-full-text)]`} onMouseOver={fullTextTip} onFocusCapture={fullTextTip}>
      <aside ref={sidebar} className="sidebar relative min-h-0 min-w-0 flex-col bg-rail
        [@media(width>700px)]:flex [@media(width>700px)]:px-[18px] [@media(width>700px)]:py-[25px]
        [@media(max-width:700px)]:[.app:not(:has(>_.content_>_main:is(.page-reader)))>&]:flex
        [@media(max-width:700px)]:[.app:has(>_.content_>_main:is(.page-reader))>&]:hidden
        [@media(max-width:700px)]:[.app:has(.artifacts-browser[data-detail],.relay_.list-detail.open)>&]:invisible
        [@media(max-width:700px)]:z-(--layer-top-bar) [@media(max-width:700px)]:pt-[env(safe-area-inset-top)]">
        <TooltipGroup>
        <div className="sidebar-top flex min-h-target-pointer shrink-0 items-center [@media(width>700px)]:mr-[-8px] [@media(width>700px)]:pl-2 [@media(max-width:700px)]:h-[60px] [@media(max-width:700px)]:pr-[max(10px,env(safe-area-inset-right))] [@media(max-width:700px)]:pl-[max(20px,env(safe-area-inset-left))]">
          <LinkButton {...brandIntent} to="/" aria-label="neenmachine" end aria-current={false} className="brand flex shrink-0 items-center gap-[11px] px-0! font-mono text-base/[19px] font-medium tracking-[-.035em] no-underline [@media(max-width:700px)]:min-h-target-coarse" viewTransition>
            <span className="grid size-[30px] shrink-0 place-items-center bg-fg text-canvas"><ShellIcon path="M5 17V7l7 7V7m7 0v10" /></span>
            neenmachine
          </LinkButton>
          <Tooltip content="jump or search" shortcut={<Caps shortcut={shortcuts.everywhere.palette} />}>
            <IconButton ref={searchTrigger} className="ml-auto shrink-0 [@media(max-width:700px)]:size-target-coarse!" aria-haspopup="dialog" aria-expanded={palette} aria-label="go to a page or search"
              aria-keyshortcuts={ariaKeys(shortcuts.everywhere.palette)}
              onClick={(event) => openDialog(event, openPalette)}>
              <Icon name="search" />
            </IconButton>
          </Tooltip>
          {!desktop && (previewDockSlot ? createPortal(agentTrigger, previewDockSlot) : agentTrigger)}
          <IconButton className="menu-button [@media(max-width:700px)]:size-target-coarse! shrink-0 text-fg! [@media(min-width:701px)]:hidden" aria-haspopup="dialog" aria-expanded={open} aria-label="open menu"
            onClick={(event) => openDialog(event, () => setMenuOpen(true))}>
            <ShellIcon path="M4 6h16M4 12h16M4 18h16" />
          </IconButton>
        </div>
        <nav id="site-nav" className="-mx-(--focus-space) mt-[26px] grid overflow-y-auto p-(--focus-space) [@media(max-width:700px)]:hidden" aria-label="main">
          {pages.map((page) => <NavItem key={page.path} {...page} active={navMatches(page.path, intent.destination.pathname)} />)}
        </nav>
        <div className="relative mt-auto flex flex-wrap items-center gap-[8px] [@media(max-width:700px)]:hidden">
          <Shortcuts />
          {desktop && agentTrigger}
          {revision && <small className="revision w-full px-3 wrap-anywhere font-mono text-2xs text-muted tabular-nums [&>code]:text-[length:1em]" title="deployed git revision">deployed <code>{revision}</code></small>}
        </div>
        <ResizeHandle name="sidebar" label="resize sidebar" edge="right" min={sidebarMin} max={() => 360} column={() => sidebar.current} />
        </TooltipGroup>
      </aside>
      <div className="content has-[>.skeleton-page.route-pending]:[&>:not(.route-pending)]:hidden! min-h-0 min-w-0 [&:not(:has(.board-editor,.board-loading))]:overflow-auto scroll-pt-2 scroll-pb-(--focus-space)" ref={content}><PreviewDockSlot.Provider value={desktop || onAgentPage ? null : setPreviewDockSlot}>{children}</PreviewDockSlot.Provider></div>
      {dockVisible && <AgentDock panel={dockPanel} close={() => setDock(false)} returnFocus={returnDockFocus} />}
      <Palette open={palette} pages={pages} onOpenChange={setPalette} returnFocus={paletteReturn} />
      <SiteMenu open={open && !desktop} pages={pages} destination={intent.destination.pathname} onOpenChange={setMenuOpen} returnFocus={opener => opener?.getClientRects().length ? opener : searchTrigger.current ?? false} />
    </div>
    {/* Outside the grid: Sonner's section is in flow and would add a row. */}
    {/* Bottom right, clear of the sidebar's `?` button. */}
    <Notices />
  </MainThreadOwner></AgentContextOwner>)
}

// Key caps for one shortcut, from the shortcut table.
export function Caps({ shortcut }: { shortcut: Shortcut }) {
  return <>{caps(shortcut).map((cap) => <kbd key={cap}>{cap}</kbd>)}</>
}

// The `?` help adds artifact shortcuts only where they apply.
function Shortcuts() {
  const artifacts = useMatch('/artifacts')
  const file = useMatch('/artifacts/:id')
  const columns = useFinderColumns(useUrlParams().get('q') ?? '') && artifacts
  return (
    <Popover label="keyboard shortcuts" side="top" trigger={(props) => <Tooltip content="keyboard shortcuts" shortcut={<kbd>?</kbd>}>
      <IconButton {...props} data-shortcuts-trigger="" aria-label="keyboard shortcuts" aria-keyshortcuts={shortcuts.everywhere.help.keys[0]}><Glyph name="help" /></IconButton>
    </Tooltip>}>
      {() => <>
        <h2 className="shortcuts-title m-0 mb-0.5 text-inherit">keyboard shortcuts</h2>
        {Object.entries(shortcuts).map(([group, rows]) => {
          if (group === 'finder columns' && !columns) return null
          if (group === 'lists' && columns) return null
          const visible: Shortcut[] = group === 'artifacts'
            ? file ? [shortcuts.artifacts.file, shortcuts.artifacts.back] : artifacts && !columns ? [shortcuts.artifacts.up] : []
            : Object.values(rows)
          if (!visible.length) return null
          return (
            <Fragment key={group}>
              <h3 className="shortcuts-group mt-3 mb-1.5 text-(length:--text-2xs) font-medium text-muted">{group}</h3>
              <dl className="shortcuts m-0 grid grid-cols-[max-content_minmax(0,1fr)] gap-x-4 gap-y-1.5 [&_div]:contents [&_dt]:flex [&_dt]:flex-wrap [&_dt]:gap-1 [&_dd]:text-fg">
                {visible.map((shortcut) => (
                  <div key={shortcut.what}><dt><Caps shortcut={shortcut} /></dt><dd>{shortcut.what}</dd></div>
                ))}
              </dl>
            </Fragment>
          )
        })}
      </>}
    </Popover>
  )
}

// A cut-off row title, breadcrumb or choice value reveals its full text on hover or keyboard focus.
function fullTextTip(event: MouseEvent | ReactFocusEvent) {
  const target = (event.target as Element).closest<HTMLElement>('.row > a, .crumbs a, .crumbs [aria-current], .choice-trigger')
  if (!target) return
  const text = target.querySelector<HTMLElement>('.row-title, .choice-value') ?? target
  const clip = target.closest('.crumbs')?.getBoundingClientRect()
  const cut = text.scrollWidth > text.clientWidth || text.scrollHeight > text.clientHeight + 1 || (clip !== undefined && target.getBoundingClientRect().right > clip.right + 1)
  if (cut) {
    target.title = text.textContent ?? ''
    target.dataset.fullText = target.title
  } else {
    target.removeAttribute('title')
    delete target.dataset.fullText
  }
}

// ⌘K on a Mac (where ctrl+K is kill-line in text fields), ctrl+K elsewhere.
const paletteKey = (event: KeyboardEvent) =>
  (mac() ? event.metaKey : event.ctrlKey) && !event.altKey && !event.shiftKey && shortcuts.everywhere.palette.keys.includes(event.key.toLowerCase())

// A ticket key as tasks names it (NM-12): a project key of 2–10 letters or digits starting with a letter, a dash
// and the ticket number. Returns the key upper-cased, as tasks stores it, or null for any other text.
export function ticketKey(text: string) {
  const key = text.trim()
  return /^[A-Za-z][A-Za-z0-9]{1,9}-[1-9][0-9]{0,8}$/.test(key) ? key.toUpperCase() : null
}

type Named = { id: string; title: string }

// The palette's rows for the typed text: a typed ticket key first, then the app pages whose name or path holds it,
// the boards and published pages whose title holds it, then handoffs to each section with text search.
// Tickets are never searched here; the last row hands the text to /tasks. The value is the URL to open.
export function paletteOptions(pages: NavPage[], text: string, { published = [], boards = [] }: { published?: Named[]; boards?: Named[] } = {}): ChoiceOption[] {
  const q = text.trim()
  const needle = q.toLowerCase()
  const found: ChoiceOption[] = pages.filter(({ path, name }) => `${name} ${path}`.toLowerCase().includes(needle))
    .map(({ path, name }) => ({ value: path, label: name, hint: path }))
  if (!q) return found
  const key = ticketKey(q)
  const titled = (items: Named[], limit: number) => items.filter(({ title }) => title.toLowerCase().includes(needle)).slice(0, limit)
  // Built here, not imported from the pages, so the shell does not pull page code into the first download.
  return [
    ...key ? [{ value: `/tasks?${new URLSearchParams({ view: 'tickets', id: key })}`, label: `open ticket ${key}`, icon: <Icon name="tasks" /> }] : [],
    ...found,
    ...titled(boards, 5).map(({ id, title }) => ({ value: `/board/${encodeURIComponent(id)}`, label: title, icon: <Icon name="board" />, hint: 'board' })),
    ...titled(published, 8).map(({ id, title }) => ({ value: `/pages/${encodeURIComponent(id)}`, label: title, icon: <Icon name="page" />, hint: 'page' })),
    { value: `/pages?${new URLSearchParams({ q })}`, label: `search pages for “${q}”`, icon: <Icon name="search" />, action: true },
    { value: `/activity?${new URLSearchParams({ q })}`, label: `search activity for “${q}”`, icon: <Icon name="search" />, action: true },
    { value: `/artifacts?${new URLSearchParams({ q, everywhere: '1' })}`, label: `search artifacts for “${q}”`, icon: <Icon name="search" />, action: true },
    { value: `/documents?${new URLSearchParams({ q })}`, label: `search documents for “${q}”`, icon: <Icon name="search" />, action: true },
    { value: `/tasks?${new URLSearchParams({ q })}`, label: `search tasks for “${q}”`, icon: <Icon name="search" />, action: true },
  ]
}

// The phone nav: a modal sheet, so the page behind is dimmed and out of reach, and escape or close returns focus to
// the menu button. A link closes the sheet first and then navigates (as the palette does), so the new page's heading
// takes focus, not the menu button.
function SiteMenu({ open, pages, destination, onOpenChange, returnFocus }: { open: boolean; pages: NavPage[]; destination: string; onOpenChange: (open: boolean) => void; returnFocus: (opener: HTMLElement | null) => HTMLElement | false }) {
  const navigate = useNavigate()
  return <Dialog open={open} onOpenChange={onOpenChange} finalFocus={returnFocus} title="main" className="site-menu [&>.dialog-title]:absolute [&>.dialog-title]:size-px [&>.dialog-title]:overflow-hidden [&>.dialog-title]:[clip-path:inset(50%)] [&>.dialog-close]:text-[length:inherit]" closeLabel="close menu">
    {(cancel, complete) => <>
      <nav className="mb-[8px] grid gap-px" aria-label="main">
        {pages.map((page) => <NavItem key={page.path} {...page} active={navMatches(page.path, destination)} onClick={(event) => {
          if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
          event.preventDefault()
          complete(() => navigate(page.path, { viewTransition: true }))
        }} />)}
      </nav>
      {cancel}
    </>}
  </Dialog>
}

// The dialog owns dismissal; the inline combobox owns the result list and keyboard selection.
function Palette({ open, pages, onOpenChange, returnFocus }: { open: boolean; pages: NavPage[]; onOpenChange: (open: boolean) => void; returnFocus: () => void }) {
  const navigate = useNavigate()
  // A pick that leaves this page hands focus to the navigation (the pending skeleton or the new page's heading), not
  // the opener. A pick on this page (a search) changes only the query, so its opener keeps focus.
  const leaving = useRef(false)
  const finalFocus = () => {
    if (!leaving.current) returnFocus()
    leaving.current = false
    return false as const
  }
  const pick = (value: string, complete: (afterClose: () => void) => void) => {
    const to = new URL(value, location.href)
    leaving.current = to.pathname !== location.pathname
    complete(() => navigate(value, { viewTransition: true }))
  }
  return <Dialog open={open} onOpenChange={onOpenChange} title="go to a page or search" className="palette [&]:p-0 [@media(max-width:700px)]:[&]:inset-[0_0_auto] [@media(max-width:700px)]:[&]:p-[env(safe-area-inset-top)_env(safe-area-inset-right)_0_env(safe-area-inset-left)] [@media(max-width:700px)]:origin-top" closeLabel="close search" finalFocus={finalFocus}>
    {(cancel, complete) => <PaletteSearch pages={pages} pick={(value) => pick(value, complete)} cancel={cancel} />}
  </Dialog>
}

function PaletteSearch({ pages, pick, cancel }: { pages: NavPage[]; pick: (value: string) => void; cancel: React.ReactNode }) {
  const [text, setText] = useState('')
  // The pages library's own query (same key), loaded on the first typed text; its module loads only then.
  const published = useQuery({
    queryKey: ['pages'], enabled: !!text.trim(), staleTime: 15_000, retry: false,
    queryFn: async context => (await import('./pages/pagesLibrary')).readPageLibrary(context),
  })
  // One cached list of board names (not a search per key); stale names are fine for a jump list.
  // shortcut: only the 50 most recent boards are named; add a `q` to the board list API when there are many more.
  const boards = useQuery({
    queryKey: ['palette', 'boards'], enabled: !!text.trim(), staleTime: 60_000, retry: false,
    queryFn: async ({ signal }) => (await (await import('./pages/boardApi')).listBoards(50, 0, signal)).items,
  })
  const options = paletteOptions(pages, text, { published: published.data, boards: boards.data })
  return <div className="palette-body flex max-h-inherit flex-col" onKeyDown={(event) => {
    // Base UI picks the highlighted row on Enter but leaves ⌘Enter to the host; the palette accepts it like Enter.
    if (event.defaultPrevented || composing(event) || event.key !== 'Enter' || !event.metaKey || !(event.target instanceof HTMLInputElement)) return
    const active = event.target.getAttribute('aria-activedescendant')
    if (active) document.getElementById(active)?.click()
  }}>
    <Combobox label="page or search text" value="" options={options} onValueChange={pick} query={text} onQueryChange={setText}
      placeholder="jump to a section or search…" inline />
    <div className="palette-footer flex items-center justify-between gap-1.5 border-t border-line-soft px-3 py-1.5 [&_.dialog-close]:ml-auto">
      <p className="palette-foot flex flex-wrap gap-x-4 gap-y-1 text-(length:--text-2xs) text-muted [.dialog_&]:m-0 [&>span]:inline-flex [&>span]:items-center [&>span]:gap-1">
        {text.trim() ? 'Search opens in the section you choose.' : <span className="pointer-coarse:hidden" aria-hidden="true">{Object.values(shortcuts['menus and the palette']).map((shortcut) => <span key={shortcut.what} className="me-4 inline-flex items-center gap-1"><Caps shortcut={shortcut} /> {shortcut.what}</span>)}</span>}
      </p>
      {cancel}
    </div>
  </div>
}
