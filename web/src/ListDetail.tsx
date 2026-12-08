import { createContext, type FocusEvent, memo, type MouseEvent, type ReactNode, type RefObject, useCallback, useContext, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react'
import type { GroupedVirtuoso, VirtuosoHandle } from 'react-virtuoso'
import { useLocation, useNavigate, useNavigationType, useSearchParams } from 'react-router'
import { intentPrefetch, useIntent } from './intentPrefetch'
import { ResizeHandle } from './AppShell'
import { Button, handledKey, Icon, ignoreHotkey } from './ui'
import { useListSelection, type ListSelection } from './useListSelection'

export const phone = '(max-width: 700px)'
// The panel overlays the list here; style.css uses the same width and the same caps (85%, else 60%).
const overlay = '(max-width: 1100px)'

// The virtual queue's list, loaded apart from the other lists. A route with a virtual queue loads it with its module, so
// its first rows render with the data: no Suspense boundary, which React reveals up to 300 ms late. Until it is loaded the
// queue shows its first rows as plain rows; a focused one hands focus to the same row in the virtual list (see Row).
let VirtualRows: typeof GroupedVirtuoso | undefined
export const loadVirtualRows = () => import('react-virtuoso').then((module) => { VirtualRows = module.GroupedVirtuoso })

// The list's scroll position per history entry, so browser back returns to the same place, and for a virtual list the row
// first on screen and its top: mounted again, it renders the rows down to that one at once and puts it back in place.
const scrolled = new Map<string, { top: number; first?: { id: string; top: number } }>()
// The virtual queue's first rows, rendered in the commit that brings the data (also as plain rows while it loads).
const firstRows = 30
// Set while a list that had focus on a row is replaced in the same commit (see the handoff effect). This relies on
// React running the old list's layout cleanup before the new list's layout mount within one commit.
let handoff = false

type PrefetchItem = (id: string) => Promise<unknown> | void

type RowProps<T> = { item: T; href?: string; selected: boolean; current?: boolean; picked?: boolean; position?: number; count?: number; tabbable: boolean; title: (item: T) => ReactNode; meta: (item: T) => ReactNode; prefetchItem?: PrefetchItem }

// `?tab=` is the open panel's view. It belongs to the selected row, so choosing another row (or none) drops it.
export function selectId(params: URLSearchParams, id: string | null) {
  const next = new URLSearchParams(params)
  if (id !== params.get('id')) next.delete('tab')
  if (id) next.set('id', id)
  else next.delete('id')
  return next
}

// The keys the focused element in the panel handles itself: Enter activates its links and buttons, and
// arrows seek media or scroll a focused text box. Its other keys (j/k, arrows on a tab or a button) move
// the list, as in Linear; text fields and menus are already left alone (ignoreHotkey).
const boxes = 'audio, video, pre, .mermaid, [role=region], [role=tabpanel]'
const panelKeeps = (target: Element, key: string) => key === 'Enter' || (key.startsWith('Arrow') && target.closest(boxes) !== null)

// Whether the list leaves this key to someone else: a text field, a menu, a modal, or the panel's focused element.
// The panel itself (focused when it opens on a phone, or after a click on its text) keeps no keys, except arrows
// when the click put the caret in a box that is not focusable (a rendered table), so the caret says where the click was.
// Code blocks are focusable: a click in one focuses it, and the first rule leaves it its arrows.
export const listSkips = (event: KeyboardEvent, panel: Element | null) => {
  const target = event.target as Element
  if (ignoreHotkey(event)) return true
  if (target !== panel) return panel?.contains(target) === true && panelKeeps(target, event.key)
  const caret = document.getSelection()?.focusNode
  const at = caret?.nodeType === 1 ? (caret as Element) : caret?.parentElement
  return event.key.startsWith('Arrow') && !!at && at !== panel && panel.contains(at) && at.closest(boxes) !== null
}

// The row a step lands on: from the open row, else from the focused row (Tab to a row, then ↓ goes to the next), else the first.
export const stepTo = (open: number, focused: number, step: number, length: number) => {
  const from = open >= 0 ? open : focused
  return from < 0 ? 0 : Math.min(Math.max(from + step, 0), length - 1)
}

export type RowLocator = ReturnType<typeof useRowLocator>

// The one owner of finding a row. Every focus path (Back, a closed panel, a row that left the list, show more, j/k, the
// tab stop) names an item id and finds its place in the full item order, never a URL key or an index into the mounted
// rows: a virtual list mounts only a window of them.
function useRowLocator(ids: readonly string[], list: RefObject<HTMLElement | null>) {
  // The virtual list's handle. It loads lazily, so a row asked for before it exists is shown once it attaches.
  const virtual = useRef<VirtuosoHandle | null>(null)
  // A flag, not the handle: the handle is a new object on every render of the virtual list.
  const [attached, setAttached] = useState(false)
  const attach = useCallback((handle: VirtuosoHandle | null) => { virtual.current = handle; setAttached(!!handle) }, [])
  const row = (id: string) => list.current?.querySelector<HTMLElement>(`[data-id="${CSS.escape(id)}"]`)
  // The one pending reveal. A newer reveal, show or focus (a close) and the unmount cancel it, so a stale one never moves focus.
  const pending = useRef<{ id: string; cancel: () => void }>(null)
  const cancel = () => { pending.current?.cancel(); pending.current = null }
  useEffect(() => cancel, [])
  // Centers a virtual row (as a mounted row, it then stays put on a close: `nearest` keeps it), and focuses it in the
  // commit that mounts it when `focus` is set and focus has not moved on (the list column takes it from an unmounted row).
  const reveal = (id: string, focus: boolean) => {
    cancel()
    const index = ids.indexOf(id), column = list.current
    if (index < 0 || !column || !virtual.current) return
    const from = document.activeElement
    const mounted = new MutationObserver(() => {
      const target = row(id)
      if (!target) return
      cancel()
      const now = document.activeElement
      if (focus && (now === from || now === column || now === document.body)) target.focus({ preventScroll: true })
    })
    mounted.observe(column, { childList: true, subtree: true })
    pending.current = { id, cancel: () => mounted.disconnect() }
    virtual.current.scrollIntoView({ index, align: 'center' })
  }
  // Puts the item's mounted row `top` px below the column's top. A virtual list lays out the rows it rendered at once again
  // by its own sizes (a few px apart), so the row is kept there through those layouts until the reader acts or 500 ms pass.
  const place = (id: string, top: number) => {
    const column = list.current
    const put = () => {
      const target = row(id)
      if (target && column) column.scrollTop += target.getBoundingClientRect().top - column.getBoundingClientRect().top - top
    }
    put()
    if (!column || !virtual.current) return
    const layouts = new MutationObserver(put)
    layouts.observe(column, { childList: true, subtree: true, attributes: true, attributeFilter: ['style'] })
    const inputs = ['wheel', 'touchstart', 'pointerdown', 'keydown']
    const stop = () => {
      layouts.disconnect()
      clearTimeout(timer)
      for (const type of inputs) window.removeEventListener(type, stop, true)
    }
    const timer = setTimeout(stop, 500)
    for (const type of inputs) window.addEventListener(type, stop, true)
  }
  // Scrolls the item's row into view without focus: now, or once the item is listed and its virtual list exists (a deep link
  // opens before both). On a phone the list scrolls under the sheet, so the row is in place when the sheet closes.
  const wanted = useRef<string | null>(null)
  const settle = () => {
    const id = wanted.current
    if (!id || !ids.includes(id)) return
    const target = row(id), column = list.current
    if (target && column) {
      target.scrollIntoView({ block: 'nearest' })
      place(id, target.getBoundingClientRect().top - column.getBoundingClientRect().top)
    } else if (virtual.current) reveal(id, false)
    else return
    wanted.current = null
  }
  // A reveal of the same row (j or Enter, then the open row's show) goes on.
  const show = (id: string | null) => {
    if (id !== null && pending.current?.id === id) return
    cancel()
    wanted.current = id
    settle()
  }
  // Focuses the item's row and scrolls it into view (a virtual row is revealed first). `still` focuses only a mounted
  // row and never scrolls, so a restored or reader-chosen scroll stays. Returns false when the item is not listed.
  const focus = (id: string | null | undefined, still = false) => {
    if (!id || !ids.includes(id)) return false
    const target = row(id)
    if (target) {
      cancel()
      target.focus({ preventScroll: true })
      if (!still) target.scrollIntoView({ block: 'nearest' })
    } else if (!still) reveal(id, true)
    return true
  }
  // The virtual list attached: show the wanted row, and give focus on the column (a plain row it replaced had it) to the
  // remembered row.
  useLayoutEffect(() => {
    if (!attached) return
    settle()
    if (document.activeElement === list.current) focus(focused, true)
  }, [attached])
  // The last focused row, and whether focus is still in the list. A focused row that leaves (the feed, a delete) hands
  // focus to the item that took its place, else the one before it; a list replaced as a whole (no neighbor stays) does not.
  // Runs on the new order, not on a focus loss: a virtual list removes the old row in a later render of its own.
  const [focused, setFocused] = useState<string>()
  const owns = useRef(false)
  // A press anywhere but this list's rows moves on from the list, also where it focuses nothing (a button in Safari).
  useEffect(() => {
    const press = (event: PointerEvent) => {
      const target = event.target as Element
      if (!list.current?.contains(target) || !target.closest('[data-id]')) owns.current = false
    }
    window.addEventListener('pointerdown', press, true)
    return () => window.removeEventListener('pointerdown', press, true)
  }, [])
  const before = useRef(ids)
  useLayoutEffect(() => {
    const previous = before.current
    before.current = ids
    if (pending.current && !ids.includes(pending.current.id)) cancel()
    if (focused === undefined || !owns.current || ids.includes(focused)) return
    const at = previous.indexOf(focused)
    if (at < 0) return
    // The last row going leaves focus on the list column, not the page.
    if (!ids.length) list.current?.focus({ preventScroll: true })
    else focus([previous[at + 1], previous[at - 1]].find((id) => id !== undefined && ids.includes(id)), true)
  }, [ids])
  return {
    row, show, focus, place, focused, virtual, attach,
    onFocus: (event: FocusEvent) => {
      // The column itself takes focus from a row that left the window (see Row), so the list keeps it.
      if (event.target === list.current) return
      const id = (event.target as HTMLElement).dataset.id
      owns.current = id !== undefined
      if (id !== undefined) setFocused(id)
    },
    onBlur: (event: FocusEvent) => { if (event.relatedTarget) owns.current = false },
  }
}

const sameFields = (a: object, b: object) => {
  const keys = Object.keys(a)
  return a === b || (keys.length === Object.keys(b).length && keys.every((key) => a[key as keyof object] === b[key as keyof object]))
}

// A row redraws only when its item's fields, its link or its selection change, so a selection move
// redraws two rows, not the list. `title` and `meta` must therefore render from the item alone: they
// are new functions on every page render and are not compared. Rows are plain links (the list follows clicks),
// because a router link redraws on every URL change.
const Row = memo(function Row({ item, href, selected, current, picked, position, count, tabbable, title, meta, prefetchItem }: RowProps<{ id: string }>) {
  const observe = useMemo(() => prefetchItem && intentPrefetch(() => prefetchItem(item.id)), [prefetchItem, item.id])
  const intent = useIntent(observe)
  // A focused row that unmounts (a virtual list scrolled it away, or it left the list) hands focus to the list column
  // before it goes, not to the page: keys and Tab still reach the list, which moves from this row (its tab stop).
  const self = useRef<HTMLLIElement>(null)
  useLayoutEffect(() => () => {
    const node = self.current
    if (node?.contains(document.activeElement)) node.closest<HTMLElement>('.list-column')?.focus({ preventScroll: true })
  }, [])
  return (
    // `selected` marks the open row (as in single lists); `picked` marks a multi-selected row. Both can show at once.
    <li ref={self} aria-posinset={position} aria-setsize={count} className={`row${current ? ' selected' : ''}${picked ? ' picked' : ''}`}>
      {href === undefined
        ? <button {...intent} type="button" className="list-select-row" data-id={item.id} tabIndex={tabbable ? 0 : -1} aria-pressed={selected}>{title(item)}</button>
        : <a {...intent} href={href} data-id={item.id} tabIndex={tabbable ? 0 : -1} aria-current={current || undefined} aria-description={selected && !current ? 'selected' : undefined}>{title(item)}</a>}
      {meta(item)}
    </li>
  )
}, (a, b) => a.href === b.href && a.selected === b.selected && a.current === b.current && a.picked === b.picked && a.position === b.position && a.count === b.count && a.tabbable === b.tabbable && a.prefetchItem === b.prefetchItem && sameFields(a.item, b.item)) as
  <T extends { id: string }>(props: RowProps<T>) => ReactNode

// A list of single-line rows. Selecting a row opens a peek panel beside it (the list takes the full
// width until then); on a phone the panel is a full-screen sheet.
// The selected row is `?id=` in the URL, next to the page's own params. Opening a row with a
// click adds a history entry; keyboard moves and closing replace it, so history is not flooded.
// Keys: up/down or j/k move, enter opens the row's href, escape closes the innermost layer (dismissOnEscape).
// The panel's left edge resizes it (one width for every page). Browser back restores the list's scroll.
// The list is one tab stop (the selected row, else the last focused one, else the first), so tab goes from the list to the panel.
// With `group`, consecutive rows with the same group name sit under one sticky heading.
// `children` follow the rows in the list column (load more, errors). `busy` dims the rows while newer ones load; they cannot be chosen until then.
export function ListDetail<T extends { id: string }>({ items: input, title, meta, panel, href, link, group, backLabel, backFocus, toolbar, children, prefetchItem, detailId, loadNext, scrollAnchor, busy, ...selection }: {
  items: T[]
  title: (item: T) => ReactNode
  meta: (item: T) => ReactNode
  // The item is undefined when `?id=` is not in the loaded rows (a later page, or deleted).
  panel: (id: string, item: T | undefined) => ReactNode
  // Enter opens this: an app path in place, or an http(s) URL in a new tab. null does nothing.
  href: (item: T) => string | null
  // Where a click on the row goes instead of selecting it (a folder opens). Keys still select it.
  link?: (item: T) => string | null
  group?: (item: T) => string
  // Warm metadata through the page’s existing detail owner; never load a renderer here.
  prefetchItem?: PrefetchItem
  backLabel?: string
  backFocus?: RefObject<HTMLElement | null>
  // Set for a virtual queue: rows are windowed and keyed by a stable id, and `?id=` carries this public key.
  detailId?: (item: T) => string
  loadNext?: () => void
  scrollAnchor?: RefObject<{ id: string; top: number } | null>
  toolbar?: ReactNode
  children?: ReactNode
  busy?: boolean
} & ListSelection) {
  const multiple = selection.selectionMode === 'multiple' ? selection : null
  const items = useMemo(() => {
    if (!multiple) return input
    const seen = new Set<string>()
    return input.filter(({ id }) => !seen.has(id) && !!seen.add(id))
  }, [input, !!multiple])
  const ids = useMemo(() => items.map(({ id }) => id), [items])
  const [params, setParams] = useSearchParams()
  const navigate = useNavigate()
  const { pathname, key } = useLocation()
  const navigation = useNavigationType()
  const selected = params.get('id')
  // The row id for a `?id=` value: a virtual queue's URL names the item by `detailId`, its row by `id`.
  const rowId = (value: string) => items.find((item) => (detailId?.(item) ?? item.id) === value)?.id ?? value
  const openItem = items.find((item) => (detailId?.(item) ?? item.id) === selected)
  const openId = openItem?.id ?? selected
  // Fast or repeated keys arrive before the URL change renders: move from the last chosen row.
  const chosen = useRef(selected)
  chosen.current = selected
  const root = useRef<HTMLDivElement>(null)
  const list = useRef<HTMLDivElement>(null)
  const [scroller, setScroller] = useState<HTMLDivElement | null>(null)
  const attachScroller = useCallback((node: HTMLDivElement | null) => { list.current = node; setScroller(node) }, [])
  // Rows that arrive before the virtual list has loaded show once it has.
  const [, setRowsLoaded] = useState(!!VirtualRows)
  useEffect(() => { if (detailId) void loadVirtualRows().then(() => setRowsLoaded(true)) }, [])
  const locator = useRowLocator(ids, list)
  const { row, virtual } = locator
  const top = useRef(0)
  const side = useRef<HTMLElement>(null)
  const titleId = useId()
  // When the panel itself takes focus, name it by its title (the first h2 of the item's view, not one in its markdown), so a screen reader
  // reads the item, not "preview". The title is set here, not by each page, and is read at focus time because the
  // view can still be loading when the panel opens. Without a title, aria-label="preview" stays the name.
  const nameByTitle = (event: FocusEvent<HTMLElement>) => {
    if (event.target !== event.currentTarget) return
    const heading = event.currentTarget.querySelector('.panel-body h2:not(.markdown h2)')
    if (!heading) return event.currentTarget.removeAttribute('aria-labelledby')
    heading.id ||= titleId
    event.currentTarget.setAttribute('aria-labelledby', heading.id)
  }

  const replace = (id: string | null) => setParams(selectId(params, id), { replace: true, preventScrollReset: true })
  const dismissPanel = () => {
    if (!chosen.current) return false
    chosen.current = null
    replace(null)
    return true
  }
  const bulk = useListSelection(multiple, ids, locator)

  // Keep the selected row in view; on a phone, move focus into the sheet that now covers the list (the sheet
  // itself, not its close button, so a deep link or a tap shows no focus ring).
  // When the panel closes (close, escape or browser back), focus returns to its row if focus was
  // in the sheet or the panel (it falls to the body when the panel goes away), or on the list column itself (a click
  // on the list's empty space, or a row click in Safari, focuses the column).
  // A layout effect, so focus lands on the row in the commit that removes the panel, not one task later.
  const shown = useRef(selected)
  // The open row comes into view, also when it arrives later (a deep link, a later page, the virtual list loading).
  useLayoutEffect(() => locator.show(openItem ? openItem.id : null), [openItem?.id])
  useLayoutEffect(() => {
    const previous = shown.current
    shown.current = selected
    const onPhone = window.matchMedia(phone).matches
    if (selected) {
      if (onPhone) side.current?.focus({ preventScroll: true })
    } else if (previous && (onPhone || document.activeElement === document.body || document.activeElement === list.current)) {
      // Resolved now: the rows may have loaded after the panel opened.
      if (locator.focus(rowId(previous))) return
      if (backFocus?.current) backFocus.current.focus()
      else if (backLabel && !locator.focus(tabbable)) list.current?.focus()
    }
  }, [selected])
  // A list replaced by a new one (a new query) while focus is on a row hands focus to the new list's tab stop.
  useLayoutEffect(() => {
    if (handoff) locator.focus(tabbable, true)
    handoff = false
    const column = list.current
    return () => {
      if (!column?.contains(document.activeElement) || column === document.activeElement) return
      handoff = true
      queueMicrotask(() => { handoff = false })
    }
  }, [])
  const listed = !!openItem

  useEffect(() => {
    // One Escape closes one layer, innermost first: the multi-selection, then the panel.
    // Menus, listboxes and dialogs handle the key before this window listener. Panel fields give Escape up; fields elsewhere keep it.
    const dismissOnEscape = (event: KeyboardEvent) => {
      if (event.isComposing || event.keyCode === 229 || (side.current?.contains(event.target as Node) ? handledKey(event) : ignoreHotkey(event))) return
      if (bulk.clear() || dismissPanel()) event.preventDefault()
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') return dismissOnEscape(event)
      const target = event.target as HTMLElement
      if (listSkips(event, side.current) || busy) return
      const step = { ArrowDown: 1, j: 1, ArrowUp: -1, k: -1 }[event.key]
      if (multiple) {
        // Keys on the list are bulk.keyDown's. From inside the open panel, j/k show the next row in it, as in single lists.
        const from = chosen.current ? ids.indexOf(rowId(chosen.current)) : -1
        if (!multiple.openOnClick || !step || from < 0 || !side.current?.contains(target)) return
        event.preventDefault()
        const next = ids[Math.min(Math.max(from + step, 0), ids.length - 1)]
        followRow(next)
        locator.focus(next)
        return
      }
      const index = items.findIndex(({ id }) => id === chosen.current)
      if (event.key === 'Enter') {
        const link = target.closest('a, button')
        // Enter on another row's link selects it, as a click would.
        if (index < 0 || (link && !(link instanceof HTMLAnchorElement && link.dataset.id === chosen.current))) return
        const to = href(items[index])
        if (!to) return
        event.preventDefault()
        if (/^https?:/.test(to)) window.open(to, '_blank', 'noopener,noreferrer')
        else navigate(to, { viewTransition: true })
        return
      }
      if (!step || items.length === 0) return
      event.preventDefault()
      const focused = target instanceof HTMLAnchorElement && list.current?.contains(target) ? items.findIndex(({ id }) => id === target.dataset.id) : -1
      const next = items[stepTo(index, focused, step, items.length)]
      chosen.current = next.id
      replace(next.id)
      // Focus follows the selection when it was on a row, so enter opens what is shown. Focus on a control in the panel
      // goes to the row too: the control is replaced with the next item's view, and focus would fall to the body.
      const active = document.activeElement
      if (list.current?.contains(active) || (active !== side.current && side.current?.contains(active))) locator.focus(next.id)
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  })

  // Rows put in front of the loaded ones (a refresh) push the old first row down: scroll by the same
  // amount so the rows on screen stay still. At the top, the new rows simply show.
  const first = useRef<{ id: string; at: number }>(null)
  // The page's saved anchor (after `N updates`): its row returns to the same place, mounted or recycled.
  const restoreAnchor = (column: HTMLElement, saved: { id: string; top: number }) => {
    const target = row(saved.id)
    const index = ids.indexOf(saved.id)
    if (target) column.scrollTop += target.getBoundingClientRect().top - column.getBoundingClientRect().top - saved.top
    else if (index >= 0) virtual.current?.scrollToIndex({ index, align: 'start', offset: -saved.top })
  }
  useLayoutEffect(() => {
    const column = list.current
    if (!column) return
    if (scrollAnchor?.current) return restoreAnchor(column, scrollAnchor.current)
    const at = (id: string) => {
      const link = row(id)
      return link && link.getBoundingClientRect().top - column.getBoundingClientRect().top + column.scrollTop
    }
    const previous = first.current
    if (previous && previous.id === items[0]?.id) return
    const moved = previous && column.scrollTop > 0 ? (at(previous.id) ?? previous.at) - previous.at : 0
    if (moved > 0) column.scrollTop += moved
    first.current = items.length ? { id: items[0].id, at: at(items[0].id) ?? 0 } : null
  }, [items])

  // Back or forward to an entry this list was showing: return to its scroll and focus the selected row; the saved scroll
  // wins over showing the open row. A virtual list mounted again does this once its rows are in (`scroller`).
  const saved = navigation === 'POP' ? scrolled.get(key) : undefined
  const returnTo = () => {
    const column = list.current
    if (!saved || !column) return
    column.scrollTop = saved.top
    if (saved.first) locator.place(saved.first.id, saved.first.top)
    locator.show(null)
    if (!(backLabel && window.matchMedia(phone).matches)) locator.focus(openId, true)
  }
  useLayoutEffect(() => {
    returnTo()
    const column = list.current
    return () => {
      const at = column?.getBoundingClientRect().top ?? 0
      const first = column && detailId ? [...column.querySelectorAll<HTMLElement>('.rows [data-id]')].find((row) => row.getBoundingClientRect().bottom > at) : undefined
      scrolled.set(key, { top: top.current, first: first && { id: first.dataset.id!, top: first.getBoundingClientRect().top - at } })
    }
  }, [key])
  useLayoutEffect(returnTo, [scroller])

  // Follow a plain click on a row link in place; modified clicks keep the browser's new tab or window.
  const urlId = (id: string) => { const item = items.find((item) => item.id === id); return item && (detailId?.(item) ?? id) }
  // The open row again (a click or Enter) adds no history entry.
  const openRow = (id: string) => {
    const to = urlId(id)
    if (to && to !== selected) setParams(selectId(params, to), { preventScrollReset: true })
  }
  // With the panel open, j/k show the next row in it, as in single lists; the move replaces the history entry.
  const followRow = (id: string) => {
    const to = urlId(id)
    if (to) { chosen.current = to; replace(to) }
  }
  // While busy the rows are stale: Enter on a focused one does nothing, like a click (the rows take no pointer events).
  const follow = (event: MouseEvent) => {
    if (busy) return event.preventDefault()
    const target = event.target as Element
    if (multiple) {
      const id = target.closest<HTMLElement>('.rows [data-id]')?.dataset.id
      if (id !== undefined && !event.defaultPrevented) bulk.selectMode(event, id, () => openRow(id))
      return
    }
    const link = target.closest<HTMLAnchorElement>('a[data-id]')
    if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
    event.preventDefault()
    const to = link.getAttribute('href')!
    navigate(to, { preventScrollReset: true, replace: to === window.location.pathname + window.location.search })
  }
  const select = (id: string) => `${pathname}?${selectId(params, id)}`

  // The last focused row is the tab stop while no row is open (after a close, or a load moved focus to a new row).
  const tabbable = multiple ? bulk.tabbable : listed ? selected : locator.focused !== undefined && ids.includes(locator.focused) ? locator.focused : ids[0]
  // Like `title` and `meta`, `group` must depend on the item alone: groups are redone only for new items.
  const groups = useMemo(() => {
    const groups: [string, T[]][] = []
    for (const item of items) {
      const name = group?.(item) ?? ''
      if (groups.length && groups[groups.length - 1][0] === name) groups[groups.length - 1][1].push(item)
      else groups.push([name, [item]])
    }
    return groups
  }, [items])

  // Virtual rows keep their element by item, not by place: a row added or removed above keeps the focused row's element.
  const keys = useMemo(() => groups.flatMap(([, rows], index) => [`group ${index}`, ...rows.map(({ id }) => id)]), [groups])
  // The rows rendered with the data: the first ones, and every row down to the open row (a deep link) and on Back the saved
  // first row, so they are placed in that commit, as in a plain list. Not the last row while more can load: Virtuoso reports
  // the end once per row count, and a report in its mounting commit reaches no `endReached` yet.
  const initialRows = Math.min(loadNext ? items.length - 1 : items.length, firstRows + Math.max(ids.indexOf(saved?.first?.id ?? ''), openId ? ids.indexOf(openId) : -1, 0))
  let counted = 0
  const starts = groups.map(([, rows]) => (counted += rows.length) - rows.length)
  const renderRow = (item: T, index?: number) => (
    <Row key={item.id} item={item} href={multiple && !multiple.openOnClick ? undefined : link?.(item) ?? select(detailId?.(item) ?? item.id)}
      selected={bulk.ids ? bulk.ids.has(item.id) : item.id === openId} current={item.id === openId} picked={bulk.ids?.has(item.id)}
      position={index === undefined ? undefined : index + 1} count={index === undefined ? undefined : items.length}
      tabbable={item.id === tabbable} title={title} meta={meta} prefetchItem={prefetchItem} />
  )
  return (
    <div ref={root} className={selected ? 'list-detail open' : 'list-detail'}>
      <div ref={detailId ? attachScroller : list} className="list-column" tabIndex={-1} onClick={follow} aria-busy={busy || undefined}
        onFocus={locator.onFocus} onBlur={locator.onBlur}
        onPointerDown={bulk.onPointerDown} onPointerMove={bulk.onPointerMove} onPointerUp={bulk.stopPress}
        onPointerCancel={bulk.stopPress} onContextMenu={bulk.onContextMenu}
        onKeyDown={multiple ? (event) => bulk.keyDown(event, openRow, multiple.openOnClick && chosen.current ? followRow : undefined) : undefined} onScroll={(event) => { top.current = event.currentTarget.scrollTop }}>
        {toolbar}
        {!detailId && bulk.bar}
        {detailId && VirtualRows ? scroller && items.length > 0 && (
          // `initialItemCount`: the first rows render in the commit that brings the data, not after the list measures itself.
          <VirtualRows ref={locator.attach} customScrollParent={scroller}
            className="rows" role="list" groupCounts={groups.map(([, rows]) => rows.length)}
            defaultItemHeight={window.matchMedia(phone).matches ? 70 : 36} initialItemCount={initialRows} overscan={180} endReached={loadNext}
            computeItemKey={(index) => keys[index] ?? index}
            groupContent={(index) => <h2 className="group-label">{groups[index]?.[0]}</h2>}
            itemContent={(index) => items[index] && renderRow(items[index], index)} />
        ) : groups.map(([name, rows], index) => {
          // A virtual queue shows its first rows here until its list loads.
          const at = starts[index], shown = detailId ? rows.slice(0, Math.max(firstRows - at, 0)) : rows
          return shown.length > 0 && (
            <section key={index}>
              {group && <h2 className="group-label">{name}</h2>}
              {/* While busy the rows take no pointer events, so a press lands here: keep focus where it was. */}
              <ul className="rows" onMouseDown={busy ? (event) => event.preventDefault() : undefined}>{shown.map((item, i) => renderRow(item, detailId && at + i))}</ul>
            </section>
          )
        })}
        <ListRows value={{ count: () => ids.length, focus: (index) => void locator.focus(ids[index]) }}>{children}</ListRows>
      </div>
      {detailId && bulk.bar}
      {selected && (
        <ResizeHandle name="panel" label="resize preview" edge="left" min={320}
          max={() => (root.current?.clientWidth ?? 0) * (window.matchMedia(overlay).matches ? 0.85 : 0.6)} column={() => side.current} />
      )}
      {selected && (
        <section ref={side} className="detail-panel" aria-label="preview" tabIndex={-1} onFocus={nameByTitle}>
          <div className="panel-bar">
            {backLabel ? <button type="button" className="button ghost" onClick={dismissPanel}><span aria-hidden="true">←</span> {backLabel}</button>
              : <button type="button" className="icon-button" aria-label="close preview" title="close (esc)"
                onClick={dismissPanel}><Icon name="close" /></button>}
          </div>
          <div className="panel-body">{panel(selected, openItem)}</div>
        </section>
      )}
    </div>
  )
}

// The rows of the list a ListMore loads into, by position in the list's items. ListDetail provides its locator; another
// (plain, fully mounted) list wraps its ListMore in `<ListRows value={mountedRows(...)}>`.
type Rows = { count: () => number; focus: (index: number) => void }
export const ListRows = createContext<Rows>({ count: () => 0, focus: () => {} })
export const mountedRows = (rows: () => ArrayLike<HTMLElement>): Rows => ({ count: () => rows().length, focus: (index) => rows()[index]?.focus() })

// The button after a list's rows that loads its next page: one button that shows the load, then a retry with the
// error, so focus stays on it throughout. When the page arrives, focus moves from it to the first new row.
// `more` is 'idle', 'loading', 'done' (nothing left: no button) or the last load's error. Keep ListMore mounted when
// the last page arrives ('done'), so it still moves focus from the removed button to the first new row.
// `children` follow the button (a count).
export function ListMore({ more, label, loading = 'loading…', onLoad, children }: { more: string; label: string; loading?: string; onLoad: () => void; children?: ReactNode }) {
  const rows = useContext(ListRows)
  const button = useRef<HTMLButtonElement>(null)
  const resume = useRef<number | null>(null)
  const busy = more === 'loading'
  const failed = !busy && more !== 'idle' && more !== 'done'
  useEffect(() => {
    if (busy || resume.current === null) return
    const shown = resume.current
    resume.current = null
    const active = document.activeElement
    if (!failed && (active === button.current || active === document.body)) rows.focus(shown)
  }, [busy])
  if (more === 'done') return null
  return (
    <p className="list-note list-more">
      {failed && <span role="alert">{more}</span>}
      <Button ref={button} className="ghost" busy={busy} onClick={() => {
        resume.current = rows.count()
        onLoad()
      }}>{busy ? loading : failed ? 'retry' : label}</Button>
      {children}
    </p>
  )
}
