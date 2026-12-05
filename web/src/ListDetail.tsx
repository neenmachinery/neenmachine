import { type FocusEvent, memo, type MouseEvent, type ReactNode, type Ref, type RefObject, useCallback, useEffect, useId, useImperativeHandle, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { type IndexLocationWithAlign, type ListProps, type StateSnapshot, Virtuoso, type VirtuosoHandle } from 'react-virtuoso'
import { flushSync } from 'react-dom'
import { useLocation, useNavigate, useNavigationType, useSearchParams } from 'react-router'
import { intentPrefetch, useIntent } from './intentPrefetch'
import { ResizeHandle } from './AppShell'
import { Icon, ignoreHotkey } from './ui'
import { useListSelection, type ListSelection } from './useListSelection'

export const phone = '(max-width: 700px)'
// The panel overlays the list here; style.css uses the same width and the same caps (85%, else 60%).
const overlay = '(max-width: 1100px)'

// The list's scroll position per history entry, so browser back returns to the same place. A list that mounts
// again (back from another page) restores from Virtuoso's state, which keeps the measured row heights.
// Every key move is a new history entry, so only the latest 50 entries are kept.
const scrolled = new Map<string, { top: number; state?: StateSnapshot }>()
const keep = (key: string, entry: { top: number; state?: StateSnapshot }) => {
  scrolled.delete(key)
  scrolled.set(key, entry)
  if (scrolled.size > 50) scrolled.delete(scrolled.keys().next().value!)
}

type PrefetchItem = (id: string) => Promise<unknown> | void

type RowProps<T> = { item: T; href?: string; selected: boolean; tabbable: boolean; position: number; count: number
  title: (item: T) => ReactNode; meta: (item: T) => ReactNode; prefetchItem?: PrefetchItem; mounted: (node: HTMLElement | null) => void | (() => void) }

// Rows by id; callers never look rows up in the DOM (only the rows near the view are in it, one render after the items).
// focusRow brings a row into view and focuses it, also when it is outside the rendered window. false: the row is not loaded,
// or it is rendered but cannot take focus now (hidden behind a phone's open panel). rowInView: the first row on screen.
export type ListDetailHandle = { focusRow: (id: string) => boolean; rowInView: () => string | undefined }

// Virtuoso renders one flat line array: group headings are lines of their own, so a row's index is the same for a deep
// link, a scroll and a key. (GroupedVirtuoso lands a deep link one row late per heading above it: NM-34.)
type Line<T> = { heading: string; key: string } | { item: T; position: number }
const RowList = (props: ListProps) => <div {...props} role="list" className="rows" />
const components = { List: RowList }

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

const sameFields = (a: object, b: object) => {
  const keys = Object.keys(a)
  return a === b || (keys.length === Object.keys(b).length && keys.every((key) => a[key as keyof object] === b[key as keyof object]))
}

// A row redraws only when its item's fields, its link or its selection change, so a selection move
// redraws two rows, not the list. `title` and `meta` must therefore render from the item alone: they
// are new functions on every page render and are not compared. Rows are plain links (the list follows clicks),
// because a router link redraws on every URL change.
const Row = memo(function Row({ item, href, selected, tabbable, position, count, title, meta, prefetchItem, mounted }: RowProps<{ id: string }>) {
  const observe = useMemo(() => prefetchItem && intentPrefetch(() => prefetchItem(item.id)), [prefetchItem, item.id])
  const intent = useIntent(observe)
  return (
    <div role="listitem" aria-posinset={position} aria-setsize={count} className={selected ? 'row selected' : 'row'}>
      {href === undefined
        ? <button {...intent} ref={mounted} type="button" className="list-select-row" data-id={item.id} tabIndex={tabbable ? 0 : -1} aria-pressed={selected}>{title(item)}</button>
        : <a {...intent} ref={mounted} href={href} data-id={item.id} tabIndex={tabbable ? 0 : -1} aria-current={selected || undefined}>{title(item)}</a>}
      {meta(item)}
    </div>
  )
}, (a, b) => a.href === b.href && a.selected === b.selected && a.tabbable === b.tabbable && a.position === b.position && a.count === b.count
  && a.prefetchItem === b.prefetchItem && sameFields(a.item, b.item)) as
  <T extends { id: string }>(props: RowProps<T>) => ReactNode

// A list of single-line rows. Selecting a row opens a peek panel beside it (the list takes the full
// width until then); on a phone the panel is a full-screen sheet.
// The selected row is `?id=` in the URL, next to the page's own params. Opening a row with a
// click adds a history entry; keyboard moves and closing replace it, so history is not flooded.
// Keys: up/down or j/k move, enter opens the row's href, escape closes the panel.
// The panel's left edge resizes it (one width for every page). Browser back restores the list's scroll.
// The list is one tab stop (the selected row, else the first), so tab goes from the list to the panel.
// With `group`, consecutive rows with the same group name sit under one sticky heading.
// `children` follow the rows in the list column (load more, errors).
// Only the rows near the view are in the DOM (Virtuoso windows them); use `ref` to focus a row by id.
export function ListDetail<T extends { id: string }>({ ref, items: input, title, meta, panel, href, link, group, backLabel, backFocus, toolbar, children, prefetchItem, ...selection }: {
  ref?: Ref<ListDetailHandle>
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
  toolbar?: ReactNode
  children?: ReactNode
} & ListSelection) {
  const multiple = selection.selectionMode === 'multiple' ? selection : null
  const items = useMemo(() => {
    if (!multiple) return input
    const seen = new Set<string>()
    return input.filter(({ id }) => !seen.has(id) && !!seen.add(id))
  }, [input, !!multiple])
  const order = useMemo(() => multiple ? items.map(({ id }) => id) : [], [items, !!multiple])
  const [params, setParams] = useSearchParams()
  const navigate = useNavigate()
  const { pathname, key } = useLocation()
  const navigation = useNavigationType()
  const selected = params.get('id')
  // Fast or repeated keys arrive before the URL change renders: move from the last chosen row. A render, or a
  // commit of an older URL the keys asked for, must not move it back; any other URL change (click, back) sets it.
  const chosen = useRef(selected)
  const asked = useRef<(string | null)[]>([])
  useLayoutEffect(() => {
    const at = asked.current.lastIndexOf(selected)
    asked.current = at < 0 ? [] : asked.current.slice(at + 1)
    if (!asked.current.length) chosen.current = selected
  }, [selected])
  const root = useRef<HTMLDivElement>(null)
  const list = useRef<HTMLDivElement>(null)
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
  const row = (id: string) => list.current?.querySelector<HTMLElement>(`[data-id="${CSS.escape(id)}"]`)
  const bulk = useListSelection(multiple, order, row)

  // Like `title` and `meta`, `group` must depend on the item alone: lines are redone only for new items.
  const { lines, lineOf, groupOf } = useMemo(() => {
    const lines: Line<T>[] = []
    const lineOf = new Map<string, number>()
    const groupOf = new Map<string, string>()
    items.forEach((item, index) => {
      const name = group?.(item) ?? ''
      if (group && (index === 0 || groupOf.get(items[index - 1].id) !== name)) lines.push({ heading: name, key: `group:${item.id}` })
      groupOf.set(item.id, name)
      lineOf.set(item.id, lines.length)
      lines.push({ item, position: index + 1 })
    })
    return { lines, lineOf, groupOf }
  }, [items])
  const virtuoso = useRef<VirtuosoHandle>(null)
  const [scroller, setScroller] = useState<HTMLDivElement | null>(null)
  useLayoutEffect(() => setScroller(list.current), [])
  const ready = !!scroller && lines.length > 0
  // A row to focus as soon as Virtuoso renders it, unless focus has moved on from where it was when that was asked.
  const pending = useRef<{ id: string; from: Element | null } | null>(null)
  const show = (id: string, focus = false) => {
    const node = row(id)
    if (node) {
      node.scrollIntoView({ block: 'nearest' })
      if (focus) node.focus({ preventScroll: true })
      return !focus || document.activeElement === node
    }
    const index = lineOf.get(id)
    if (index === undefined) return false
    if (focus) pending.current = { id, from: document.activeElement }
    virtuoso.current?.scrollToIndex({ index, align: 'center' })
    return true
  }
  // The first row on screen, found after each scroll or window change.
  const inView = useRef<string>(undefined)
  useImperativeHandle(ref, () => ({ focusRow: (id) => show(id, true), rowInView: () => inView.current }))

  // After a scroll or a window change: the sticky label names the group of the first row below it, and the list
  // column is the tab stop while the tabbable row is outside the window.
  const label = useRef<HTMLDivElement>(null)
  const [heading, setHeading] = useState<string>()
  const [push, setPush] = useState(0)
  const shift = useRef(0)
  const [columnTab, setColumnTab] = useState(false)
  const live = useRef({ items, groupOf, tabbable: undefined as string | undefined })
  const frame = useRef(0)
  const schedule = useCallback(() => {
    frame.current ||= requestAnimationFrame(() => {
      frame.current = 0
      const column = list.current
      if (!column) return
      const { groupOf, tabbable } = live.current
      setColumnTab(!!tabbable && !column.querySelector(`[data-id="${CSS.escape(tabbable)}"]`))
      // The label's place without its push (the transform moves its box).
      const box = (label.current ?? column).getBoundingClientRect()
      const labelTop = box.top - shift.current, line = label.current ? box.bottom - shift.current : box.top
      inView.current = [...column.querySelectorAll<HTMLElement>('.rows [data-id]')].find((node) => node.getBoundingClientRect().top >= line - 1)?.dataset.id
      if (!label.current) return
      // As CSS sticky: the label names the group at its top edge, and the next heading pushes it up.
      const lines = [...column.querySelectorAll<HTMLElement>('.rows .row, .rows h2.group-label')]
      const at = lines.find((node) => node.getBoundingClientRect().bottom > labelTop + 0.5)
      const next = lines.find((node) => node.tagName === 'H2' && node.getBoundingClientRect().top > labelTop + 0.5)
      flushSync(() => {
        setHeading(at?.tagName === 'H2' ? at.textContent! : at && groupOf.get(at.querySelector<HTMLElement>('[data-id]')!.dataset.id!))
        setPush(shift.current = next ? Math.min(0, next.getBoundingClientRect().top - (labelTop + box.height)) : 0)
      })
    })
  }, [])
  useEffect(() => () => cancelAnimationFrame(frame.current), [])
  const mounted = useCallback((node: HTMLElement | null) => {
    // React 19 calls the returned cleanup on unmount, never this with null.
    if (!node) return
    // Unless focus has gone to another control since. Virtuoso hides a new window until it reaches its first
    // location, and a hidden row takes no focus: try again for up to a second of frames.
    const id = node.dataset.id!
    const take = (frames: number) => {
      const want = pending.current
      if (want?.id !== id || !node.isConnected) return
      const active = document.activeElement
      if (!(active === want.from || active === document.body || active === list.current || side.current?.contains(active))) return void (pending.current = null)
      node.focus({ preventScroll: true })
      if (document.activeElement === node || !frames) pending.current = null
      else requestAnimationFrame(() => take(frames - 1))
    }
    take(60)
    schedule()
    return () => {
      if (pending.current?.id === id) pending.current = null
      schedule()
      if (document.activeElement !== node) return
      // A focused row that leaves the window hands focus to the column, so keys still move from it. A row whose item
      // is gone hands it to the item now at its place, else the one before it; that row takes it when it renders.
      const { items, groupOf } = live.current
      const next = groupOf.has(id) ? undefined : items[Math.min(Number(node.parentElement?.getAttribute('aria-posinset')) - 1, items.length - 1)]
      const target = next && row(next.id)
      ;(target || list.current)?.focus({ preventScroll: true })
      if (next && !target) pending.current = { id: next.id, from: list.current }
    }
  }, [])

  // Keep the selected row in view; on a phone, move focus into the sheet that now covers the list (the sheet
  // itself, not its close button, so a deep link or a tap shows no focus ring).
  // When the panel closes (close, escape or browser back), focus returns to its row if focus was
  // in the sheet or the panel (it falls to the body when the panel goes away), or on the list column itself (a click
  // on the list's empty space, or a row click in Safari, focuses the column).
  const shown = useRef(selected)
  useEffect(() => {
    const previous = shown.current
    shown.current = selected
    const onPhone = window.matchMedia(phone).matches
    if (selected) {
      // Back already put the list where it was.
      if (!restored.current) show(selected)
      if (onPhone) side.current?.focus({ preventScroll: true })
    } else if (previous && (onPhone || document.activeElement === document.body || document.activeElement === list.current)) {
      const fallback = backLabel ? list.current?.querySelector<HTMLElement>('[data-id][tabindex="0"]') ?? list.current : null
      if (!show(previous, true)) (backFocus?.current ?? fallback)?.focus()
    }
    restored.current = false
  }, [selected])
  // A linked row that arrives with a later page comes into view then.
  const listed = !!selected && lineOf.has(selected)
  useEffect(() => { if (listed && !restored.current) show(chosen.current!) }, [listed])

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (listSkips(event, side.current)) return
      const target = event.target as HTMLElement
      if (event.key === 'Escape') {
        if (!chosen.current) return
        event.preventDefault()
        chosen.current = null
        asked.current.push(null)
        replace(null)
        return
      }
      if (multiple) return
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
      const step = { ArrowDown: 1, j: 1, ArrowUp: -1, k: -1 }[event.key]
      if (!step || items.length === 0) return
      event.preventDefault()
      const focused = target instanceof HTMLAnchorElement && list.current?.contains(target) ? items.findIndex(({ id }) => id === target.dataset.id) : -1
      const next = items[stepTo(index, focused, step, items.length)]
      chosen.current = next.id
      asked.current.push(next.id)
      replace(next.id)
      // Focus follows the selection when it was on a row, so enter opens what is shown. Focus on a control in the panel
      // goes to the row too: the control is replaced with the next item's view, and focus would fall to the body.
      const active = document.activeElement
      if (list.current?.contains(active) || (active !== side.current && side.current?.contains(active))) show(next.id, true)
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  })

  // A change above the view (rows put in front, inserted or removed above it, or moved past it) keeps the first row
  // on screen still: Virtuoso keeps the rows on screen still when its first index drops by the lines put in front, and
  // rises by the lines taken away. At the top, the new rows simply show.
  // shortcut: the first index starts at 1,000,000, so a list keeps its rows still for its first million lines put in front.
  const [front, setFront] = useState({ lines, lineOf, index: 1_000_000 })
  if (front.lines !== lines) {
    const was = front.lineOf.get(inView.current ?? ''), now = lineOf.get(inView.current ?? '')
    setFront({ lines, lineOf, index: front.index - (top.current > 0 && was !== undefined && now !== undefined ? now - was : 0) })
  }

  // Back or forward to an entry this list was showing: return to its scroll and focus the selected row.
  // A list that mounts again starts from the saved Virtuoso state instead (`start`).
  const restored = useRef(false)
  const saved = navigation === 'POP' ? scrolled.get(key) : undefined
  useLayoutEffect(() => {
    if (saved && list.current) {
      restored.current = true
      list.current.scrollTop = top.current = saved.top
      if (selected && !(backLabel && window.matchMedia(phone).matches)) {
        const node = row(selected)
        if (node) node.focus({ preventScroll: true })
        else {
          // The row is outside the window (or the window is still opening): the column holds focus until it renders.
          list.current.focus({ preventScroll: true })
          pending.current = { id: selected, from: list.current }
        }
      }
    }
    return () => {
      const entry: { top: number; state?: StateSnapshot } = { top: top.current }
      virtuoso.current?.getState((state) => { entry.state = state })
      keep(key, entry)
    }
  }, [key])
  // Where a new window opens: the saved state on back, else centred on a deep-linked row, else the top.
  // Only one of the two props is passed: an undefined initialTopMostItemIndex overrides a restored state.
  const start = useRef<{ initialTopMostItemIndex: IndexLocationWithAlign } | { restoreStateFrom: StateSnapshot } | object>(null)
  if (!ready) start.current = null
  else start.current ??= saved?.state ? { restoreStateFrom: saved.state }
    : selected && lineOf.has(selected) ? { initialTopMostItemIndex: { index: lineOf.get(selected)!, align: 'center' } } : {}

  // Follow a plain click on a row link in place; modified clicks keep the browser's new tab or window.
  const follow = (event: MouseEvent) => {
    const target = event.target as Element
    if (multiple) {
      const id = target.closest<HTMLButtonElement>('.list-select-row')?.dataset.id
      if (id !== undefined && !event.defaultPrevented) bulk.selectMode(event, id)
      return
    }
    const link = target.closest<HTMLAnchorElement>('a[data-id]')
    if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
    event.preventDefault()
    const to = link.getAttribute('href')!
    navigate(to, { preventScrollReset: true, replace: to === window.location.pathname + window.location.search })
  }
  const select = (id: string) => `${pathname}?${selectId(params, id)}`

  const tabbable = multiple ? bulk.tabbable : listed ? selected : items[0]?.id
  live.current = { items, groupOf, tabbable: tabbable ?? undefined }
  useEffect(schedule, [lines, tabbable])

  return (
    <div ref={root} className={selected ? 'list-detail open' : 'list-detail'}>
      <div ref={list} className="list-column" tabIndex={columnTab ? 0 : -1} onClick={follow}
        onFocus={multiple ? bulk.onFocus : undefined} onBlur={multiple ? bulk.onBlur : undefined}
        onKeyDown={multiple ? (event) => bulk.keyDown(event, (id) => setParams(selectId(params, id), { preventScrollReset: true })) : undefined} onScroll={(event) => {
          top.current = event.currentTarget.scrollTop
          schedule()
        }}>
        {toolbar}
        {bulk.bar}
        {/* The heading lines scroll with the rows; this one label stays at the top, over them, for the group in view. */}
        {group && ready && <div ref={label} className="group-label" aria-hidden="true" style={{ marginBottom: 'calc(-1 * var(--group-label-height))', transform: push ? `translateY(${push}px)` : undefined }}>{heading}</div>}
        {ready && <Virtuoso ref={virtuoso} customScrollParent={scroller} data={lines} firstItemIndex={front.index} components={components}
          {...start.current} increaseViewportBy={240}
          computeItemKey={(_, line) => 'item' in line ? line.item.id : line.key}
          itemContent={(_, line) => 'item' in line
            ? <Row item={line.item} href={multiple ? undefined : link?.(line.item) ?? select(line.item.id)}
              selected={bulk.ids ? bulk.ids.has(line.item.id) : line.item.id === selected} tabbable={!columnTab && line.item.id === tabbable}
              position={line.position} count={items.length} title={title} meta={meta} prefetchItem={prefetchItem} mounted={mounted} />
            : <h2 className="group-label">{line.heading}</h2>} />}
        {children}
      </div>
      {selected && (
        <ResizeHandle name="panel" label="resize preview" edge="left" min={320}
          max={() => (root.current?.clientWidth ?? 0) * (window.matchMedia(overlay).matches ? 0.85 : 0.6)} column={() => side.current} />
      )}
      {selected && (
        <section ref={side} className="detail-panel" aria-label="preview" tabIndex={-1} onFocus={nameByTitle}>
          <div className="panel-bar">
            {backLabel ? <button type="button" className="button ghost" onClick={() => replace(null)}><span aria-hidden="true">←</span> {backLabel}</button>
              : <button type="button" className="icon-button" aria-label="close preview" title="close (esc)"
                onClick={() => replace(null)}><Icon name="close" /></button>}
          </div>
          <div className="panel-body">{panel(selected, listed ? (lines[lineOf.get(selected)!] as { item: T }).item : undefined)}</div>
        </section>
      )}
    </div>
  )
}
