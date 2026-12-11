import { AgentContextOwner } from './AgentContextRef'
import { AgentDock, PreviewDockTrigger, useAgentPanel } from './AgentDock'
import { agentNavigationState, AgentSession } from './pages/AgentSession'
import { useQuery } from '@tanstack/react-query'
import { Dialog, openDialog } from './Dialog'
import { Fragment, type MouseEvent, type PointerEvent, type ReactNode, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useLocation, useMatch, useNavigate, useNavigation, useNavigationType } from 'react-router'
import { type intentPrefetch, useIntent } from './intentPrefetch'
import { useUrlParams } from './urlParams'
import { ariaKeys, caps, mac, type Shortcut, shortcuts } from './shortcuts'
import { Notices } from './notice'
import { store, stored } from './storage'
import { Button, closePopups, Combobox, composing, type ChoiceOption, expandedTrigger, focusLanding, Glyph, handledKey, holdsFocus, Icon, IconButton, type IconName, ignoreHotkey, LinkButton, ListRow, popupsOpen, Popover, Tooltip, underModal, useDesktop, useFinderColumns } from './ui'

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
    <div className={`absolute inset-y-0 ${edge === 'left' ? '-left-[4px]' : '-right-[4px]'} z-[6] w-[8px] cursor-col-resize touch-none focus-visible:outline-none after:absolute after:inset-y-0 after:inset-x-[3px] after:rounded-control after:bg-fg after:opacity-0 after:transition-[opacity] after:duration-[120ms] after:[transition-timing-function:ease] [@media(hover:hover)]:hover:after:opacity-100 [@media(hover:hover)]:hover:after:delay-[150ms] focus-visible:after:opacity-100 focus-visible:after:delay-0 active:after:opacity-100 active:after:delay-0 [@media(max-width:700px)]:hidden ${name === 'panel' ? 'resize-handle [.list-detail>&]:relative [.list-detail>&]:inset-auto [.list-detail>&]:[grid-area:1/1/2/-1] [.list-detail>&]:justify-self-end [.list-detail>&]:self-stretch [.list-detail>&]:z-[4] [.list-detail>&]:mr-[calc(var(--panel-w)-4px)]' : ''}`} role="separator" aria-orientation="vertical" aria-label={label} tabIndex={0}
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

const collapsedKey = 'nm.sidebar-collapsed'

// The frame around every page: a sidebar with the nav, and the page beside it. On a desktop the sidebar
// can be resized from its right edge and collapsed to an icon rail (button or `[`).
// At phone width the sidebar is a top bar whose menu button opens the nav.
type NavPage = { path: string; name: string; icon: IconName; observe?: ReturnType<typeof intentPrefetch> }

// The collapsed rail hides the label visually, so the tooltip names the link; expanded, the label is visible.
function NavItem({ path, name, icon, observe, rail, onClick }: NavPage & { rail: boolean; onClick?: (event: MouseEvent<HTMLAnchorElement>) => void }) {
  return <Tooltip content={name} placement="right" disabled={!rail}>
    <ListRow {...useIntent(observe)} to={path} state={agentNavigationState(path)} end={path === '/'} viewTransition onClick={onClick}
      className={`flex items-center gap-[10px] font-mono text-[13px]/[20px] font-medium text-muted no-underline ${rail ? '[&]:px-0 justify-center' : ''}`}>
      <Icon name={icon} /><span className={rail ? 'nav-label absolute size-px overflow-hidden [clip-path:inset(50%)] whitespace-nowrap' : 'nav-label'}>{name}</span>
    </ListRow>
  </Tooltip>
}

export function AppShell({ pages, revision, children }: { pages: NavPage[]; revision?: string; children: ReactNode }) {
  const [open, setOpen] = useState(false)
  const [palette, setPalette] = useState(false)
  const [collapsed, setCollapsed] = useState(() => stored(collapsedKey) === '1')
  // The sidebar's minimum width has one owner, `--sidebar-min` in app.css, which also clamps the grid column.
  const [sidebarMin] = useState(() => parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--sidebar-min')))
  // The rail exists only on a desktop; at phone width the menu shows the labels, so no tooltips.
  const desktop = useDesktop()
  const sidebar = useRef<HTMLElement>(null)
  const { pathname, key } = useLocation()
  const onAgentPage = pathname === '/agent'
  const [dock, setDock] = useState(false)
  const dockPanel = useAgentPanel()
  const dockVisible = dock && !onAgentPage
  const dockTrigger = useRef<HTMLButtonElement>(null)
  const previewDockTrigger = useRef<HTMLButtonElement>(null)
  const dockOpener = useRef<HTMLElement>(null)
  const visibleDockTrigger = () => previewDockTrigger.current?.getClientRects().length ? previewDockTrigger.current : dockTrigger.current
  const returnDockFocus = () => dockOpener.current?.isConnected ? dockOpener.current : visibleDockTrigger()
  const toggleDock = () => {
    if (dockVisible) {
      const target = returnDockFocus()
      if (target) target.focus()
    }
    else {
      const opener = document.activeElement
      dockOpener.current = opener instanceof HTMLElement && opener !== document.body ? opener : visibleDockTrigger()
      closePopups()
    }
    setDock(!dockVisible)
  }
  useLayoutEffect(() => { if (dockVisible && dockPanel) document.querySelector<HTMLElement>('#agent-dock .agent-dock-switcher')?.focus() }, [dockVisible, dockPanel])
  const navigation = useNavigationType()
  const nextPath = useNavigation().location?.pathname
  const content = useRef<HTMLDivElement>(null)
  const previousPath = useRef<string>(null)
  // The palette's input takes focus as it mounts, before Base UI records the opener, so the shell keeps it.
  const paletteOpener = useRef<Element | null>(null)
  // An open list or menu holds focus in its popup; its trigger is the real opener, and the popup closes first so the
  // palette's first click acts. Only an expanded trigger counts: a tooltip's trigger is marked open too.
  const openPalette = () => {
    const focused = document.activeElement
    paletteOpener.current = (popupsOpen() ? document.querySelector(expandedTrigger) : null) ?? focused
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
  // A route change or a resize across phone width closes the phone menu, so narrowing again does not reopen it.
  useEffect(() => setOpen(false), [pathname, nextPath, desktop])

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

  const toggle = () => {
    store(collapsedKey, collapsed ? '0' : '1')
    setCollapsed(!collapsed)
  }
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (!shortcuts.everywhere.sidebar.keys.includes(event.key) || ignoreHotkey(event)) return
      event.preventDefault()
      toggle()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  })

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

  const agentTrigger = (preview: boolean) => {
    if (onAgentPage) return null
    const expanded = !preview && desktop && !collapsed
    const Trigger = expanded ? Button : IconButton
    return <Tooltip content="agent dock" shortcut={<Caps shortcut={shortcuts.everywhere.agent} />} disabled={expanded}>
      <Trigger ref={preview ? previewDockTrigger : dockTrigger}
        className={preview
          ? 'agent-preview-trigger [@media(max-width:700px)]:[.panel-bar:has(>&)]:flex [@media(max-width:700px)]:[.panel-bar:has(>&)]:items-center [@media(max-width:700px)]:[.panel-bar:has(>&)]:justify-between'
          : `agent-shell-trigger [@media(max-width:700px)]:flex-none [@media(max-width:700px)]:[.app:has(.panel-bar_.agent-preview-trigger)_&]:invisible ${expanded ? 'w-full text-start' : '[@media(min-width:701px)]:mx-auto'}`}
        aria-label="agent dock" aria-expanded={dockVisible} aria-haspopup={dockPanel ? undefined : 'dialog'}
        aria-keyshortcuts={ariaKeys(shortcuts.everywhere.agent)} onClick={(event) => openDialog(event, toggleDock)}>
        <Icon name="agent" />
        {expanded && <><span>Agent</span><span className="key-hint pointer-coarse:hidden ms-auto"><Caps shortcut={shortcuts.everywhere.agent} /></span></>}
      </Trigger>
    </Tooltip>
  }

  return (<AgentContextOwner><AgentSession dockOpen={dockVisible} onPage={onAgentPage}>
    <div className={`app grid h-dvh
      ${dockVisible && dockPanel
        ? `grid-cols-[var(--shell-sidebar)_minmax(0,1fr)_clamp(22rem,var(--agent-dock-width,26rem),36rem)] ${collapsed ? '[--shell-sidebar:56px]' : '[--shell-sidebar:clamp(var(--sidebar-min),var(--sidebar-width),360px)]'}`
        : `grid-cols-[var(--shell-sidebar)_minmax(0,1fr)] [--shell-sidebar:clamp(var(--sidebar-min),var(--sidebar-width),360px)] ${collapsed ? '[@media(min-width:701px)]:[--shell-sidebar:56px] [@media(min-width:701px)]:pointer-coarse:[--shell-sidebar:calc(var(--spacing-target-coarse)+17px)]' : ''}`}
      [@media(max-width:700px)]:grid-cols-[minmax(0,1fr)]
      [@media(max-width:700px)]:[&:not(:has(>_.content_>_main.page-reader,>_.content_>_main.agent-selected))]:grid-rows-[auto_minmax(0,1fr)]
      [@media(max-width:700px)]:has-[>_.content_>_main:is(.page-reader,.agent-selected)]:grid-rows-[minmax(0,1fr)]`} onMouseOver={fullTextTip}>
      <aside ref={sidebar} className={`sidebar relative min-h-0 flex-col gap-[8px] bg-canvas
        [@media(width>700px)]:flex [@media(width>700px)]:[border-right:1px_solid_var(--color-line-soft)]
        [@media(max-width:700px)]:[.app:not(:has(>_.content_>_main:is(.page-reader,.agent-selected)))>&]:flex
        [@media(max-width:700px)]:[.app:has(>_.content_>_main:is(.page-reader,.agent-selected))>&]:hidden
        [@media(max-width:700px)]:[.app:has(.artifacts-browser[data-detail],.relay_.list-detail.open)>&]:invisible
        [@media(max-width:700px)]:z-(--layer-top-bar) [@media(max-width:700px)]:[border-bottom:1px_solid_var(--color-line-soft)]
        [@media(max-width:700px)]:[padding:calc(4px+env(safe-area-inset-top))_8px_4px_10px]
        ${collapsed && desktop ? '[@media(width>700px)]:[padding:10px_8px_12px]' : '[@media(width>700px)]:[padding:10px_10px_12px]'}`}>
        <div className={`sidebar-top flex h-[32px] items-center justify-between pointer-coarse:h-(--spacing-target-coarse)
          [@media(min-width:701px)]:pointer-coarse:-mr-[8px] [@media(max-width:700px)]:h-(--spacing-target-coarse) [&>.icon-button]:flex-none
          ${collapsed ? '[@media(min-width:701px)]:[&]:h-auto [@media(min-width:701px)]:flex-col [@media(min-width:701px)]:gap-[8px] [@media(min-width:701px)]:[&]:mr-0' : ''}`}>
          <LinkButton {...brandIntent} to="/" className={`brand flex items-center gap-[8px] font-mono text-[13px]/[20px] font-medium tracking-[-.01em] no-underline pointer-coarse:gap-[6px] ${collapsed ? 'justify-center p-[6px]' : 'mr-auto'}`} viewTransition>
            <span className="grid size-[20px] place-items-center rounded-control bg-fg font-medium text-[12px]/[1] text-canvas" aria-hidden="true">n</span><span className={`nav-label truncate ${collapsed ? '[@media(min-width:701px)]:absolute [@media(min-width:701px)]:size-px [@media(min-width:701px)]:[clip-path:inset(50%)]' : ''}`}>neenmachine</span>
          </LinkButton>
          <Tooltip content="search" shortcut={<Caps shortcut={shortcuts.everywhere.palette} />}>
            <IconButton className="pointer-coarse:[&]:w-auto pointer-coarse:px-[10px]" aria-haspopup="dialog" aria-expanded={palette} aria-label="go to a page or search"
              aria-keyshortcuts={ariaKeys(shortcuts.everywhere.palette)}
              onClick={(event) => openDialog(event, openPalette)}>
              <Icon name="search" /><span className="hidden pointer-coarse:ml-[6px] pointer-coarse:inline">search</span>
            </IconButton>
          </Tooltip>
          {!desktop && agentTrigger(false)}
          <IconButton className="menu-button [@media(min-width:701px)]:hidden" aria-haspopup="dialog" aria-expanded={open} aria-label="open menu"
            onClick={(event) => openDialog(event, () => setOpen(true))}>
            <Icon name="menu" />
          </IconButton>
          <Tooltip content={`${collapsed ? 'expand' : 'collapse'} sidebar`} shortcut={<Caps shortcut={shortcuts.everywhere.sidebar} />}>
            <IconButton aria-expanded={!collapsed} aria-controls="site-nav"
              aria-label={collapsed ? 'expand sidebar' : 'collapse sidebar'} aria-keyshortcuts={ariaKeys(shortcuts.everywhere.sidebar)} onClick={toggle}>
              <Icon name="sidebar" />
            </IconButton>
          </Tooltip>
        </div>
        <nav id="site-nav" className="grid gap-px [@media(max-width:700px)]:hidden" aria-label="main">
          {pages.map((page) => <NavItem key={page.path} {...page} rail={collapsed && desktop} />)}
        </nav>
        <div className={`relative mt-auto flex flex-wrap items-center gap-[8px] [@media(max-width:700px)]:hidden ${collapsed ? '[&>.icon-button]:mx-auto' : ''}`}>
          {/* `?` first: the home-only revision after it must not move it. */}
          <Shortcuts />
          {desktop && agentTrigger(false)}
          {revision && !collapsed && <small className="revision px-[8px] font-mono text-[12px]/[18px] text-muted tabular-nums [&>code]:text-[length:1em]" title="deployed git revision">deployed <code>{revision}</code></small>}
        </div>
        {!collapsed && <ResizeHandle name="sidebar" label="resize sidebar" edge="right" min={sidebarMin} max={() => 360} column={() => sidebar.current} />}
      </aside>
      <div className="content has-[>.skeleton-page.route-pending]:[&>:not(.route-pending)]:hidden! min-h-0 min-w-0 [&:not(:has(.board-editor,.board-loading))]:overflow-auto scroll-pt-[calc(var(--header-height)+8px)]" ref={content}><PreviewDockTrigger.Provider value={agentTrigger(true)}>{children}</PreviewDockTrigger.Provider></div>
      {dockVisible && <AgentDock panel={dockPanel} close={() => setDock(false)} returnFocus={returnDockFocus} />}
      <Palette open={palette} pages={pages} onOpenChange={setPalette} returnFocus={paletteReturn} />
      <SiteMenu open={open && !desktop} pages={pages} onOpenChange={setOpen} />
    </div>
    {/* Outside the grid: Sonner's section is in flow and would add a row. */}
    {/* Bottom right, clear of the sidebar's `?` button. */}
    <Notices />
  </AgentSession></AgentContextOwner>)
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
              <h3 className="shortcuts-group mt-3 mb-1.5 text-[11px] font-medium text-muted">{group}</h3>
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

// A cut-off row title, breadcrumb or choice value shows its full text on hover. Checked on hover, so only the
// hovered element is measured.
function fullTextTip(event: MouseEvent) {
  const target = (event.target as Element).closest<HTMLElement>('.row > a, .crumbs a, .crumbs [aria-current], .choice-trigger')
  if (!target) return
  const text = target.querySelector<HTMLElement>('.row-title, .choice-value') ?? target
  const clip = target.closest('.crumbs')?.getBoundingClientRect()
  const cut = text.scrollWidth > text.clientWidth || text.scrollHeight > text.clientHeight + 1 || (clip !== undefined && target.getBoundingClientRect().right > clip.right + 1)
  if (cut) target.title = text.textContent ?? ''
  else target.removeAttribute('title')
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
// the boards and published pages whose title holds it, then, for any text, a search of pages, activity, artifacts
// and, always last, tasks. Tickets are never searched here; the last row hands the text to /tasks. The value is the URL to open.
export function paletteOptions(pages: { path: string; name: string; icon: IconName }[], text: string, { published = [], boards = [] }: { published?: Named[]; boards?: Named[] } = {}): ChoiceOption[] {
  const q = text.trim()
  const needle = q.toLowerCase()
  const found: ChoiceOption[] = pages.filter(({ path, name }) => `${name} ${path}`.toLowerCase().includes(needle))
    .map(({ path, name, icon }) => ({ value: path, label: name, icon: <Icon name={icon} />, hint: path }))
  if (!q) return found
  const key = ticketKey(q)
  const titled = (items: Named[], limit: number) => items.filter(({ title }) => title.toLowerCase().includes(needle)).slice(0, limit)
  // Built here, not imported from the pages, so the shell does not pull page code into the first download.
  return [
    ...key ? [{ value: `/tasks?${new URLSearchParams({ view: 'tickets', id: key })}`, label: `open ticket ${key}`, icon: <Icon name="tasks" /> }] : [],
    ...found,
    ...titled(boards, 5).map(({ id, title }) => ({ value: `/board/${encodeURIComponent(id)}`, label: title, icon: <Icon name="board" />, hint: 'board' })),
    ...titled(published, 8).map(({ id, title }) => ({ value: `/pages/${encodeURIComponent(id)}`, label: title, icon: <Icon name="page" />, hint: 'page' })),
    { value: `/pages?${new URLSearchParams({ q })}`, label: `search pages for “${q}”`, icon: <Icon name="search" /> },
    { value: `/activity?${new URLSearchParams({ q })}`, label: `search activity for “${q}”`, icon: <Icon name="search" /> },
    { value: `/artifacts?${new URLSearchParams({ q, everywhere: '1' })}`, label: `search artifacts for “${q}”`, icon: <Icon name="search" /> },
    { value: `/tasks?${new URLSearchParams({ q })}`, label: `search tasks for “${q}”`, icon: <Icon name="search" /> },
  ]
}

// The phone nav: a modal sheet, so the page behind is dimmed and out of reach, and escape or close returns focus to
// the menu button. A link closes the sheet first and then navigates (as the palette does), so the new page's heading
// takes focus, not the menu button.
function SiteMenu({ open, pages, onOpenChange }: { open: boolean; pages: NavPage[]; onOpenChange: (open: boolean) => void }) {
  const navigate = useNavigate()
  return <Dialog open={open} onOpenChange={onOpenChange} title="main" className="site-menu [&>.dialog-title]:absolute [&>.dialog-title]:size-px [&>.dialog-title]:overflow-hidden [&>.dialog-title]:[clip-path:inset(50%)] [&>.dialog-close]:text-[length:inherit]" closeLabel="close menu">
    {(cancel, complete) => <>
      <nav className="mb-[8px] grid gap-px" aria-label="main">
        {pages.map((page) => <NavItem key={page.path} {...page} rail={false} onClick={(event) => {
          if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
          event.preventDefault()
          complete(() => navigate(page.path, { state: agentNavigationState(page.path), viewTransition: true }))
        }} />)}
      </nav>
      {cancel}
    </>}
  </Dialog>
}

// The dialog owns dismissal; the inline combobox owns the result list and keyboard selection.
function Palette({ open, pages, onOpenChange, returnFocus }: { open: boolean; pages: { path: string; name: string; icon: IconName }[]; onOpenChange: (open: boolean) => void; returnFocus: () => void }) {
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
    complete(() => navigate(value, { state: agentNavigationState(value), viewTransition: true }))
  }
  return <Dialog open={open} onOpenChange={onOpenChange} title="go to a page or search" className="palette [&]:p-0 [@media(max-width:700px)]:[&]:inset-[0_0_auto] [@media(max-width:700px)]:[&]:p-[env(safe-area-inset-top)_env(safe-area-inset-right)_0_env(safe-area-inset-left)] [@media(max-width:700px)]:origin-top" closeLabel="close search" finalFocus={finalFocus}>
    {(cancel, complete) => <PaletteSearch pages={pages} pick={(value) => pick(value, complete)} cancel={cancel} />}
  </Dialog>
}

function PaletteSearch({ pages, pick, cancel }: { pages: { path: string; name: string; icon: IconName }[]; pick: (value: string) => void; cancel: React.ReactNode }) {
  const [text, setText] = useState('')
  // The pages library's own query (same key), loaded on the first typed text; its module loads only then.
  const published = useQuery({
    queryKey: ['pages'], enabled: !!text.trim(), staleTime: 15_000, retry: false,
    queryFn: async context => (await import('./pages/pagesQuery')).readPageLibrary(context),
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
      placeholder="go to a page or search…" inline />
    <div className="palette-footer flex items-center justify-between gap-1.5 border-t border-line-soft px-3 py-1.5 [&_.dialog-close]:ml-auto">
      <p className="palette-foot flex flex-wrap gap-x-4 gap-y-1 text-[12px] text-muted [.dialog_&]:m-0 [&>span]:inline-flex [&>span]:items-center [&>span]:gap-1 pointer-coarse:hidden" aria-hidden="true">
        {Object.values(shortcuts['menus and the palette']).map((shortcut) => <span key={shortcut.what}><Caps shortcut={shortcut} /> {shortcut.what}</span>)}
      </p>
      {cancel}
    </div>
  </div>
}
