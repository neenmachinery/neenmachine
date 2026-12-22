import { PreviewDockSlot } from './AgentDock'
import { createContext, type FocusEvent, memo, type MouseEvent, type ReactNode, type RefObject, useEffect, useId, useContext, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { useLocation, useNavigate, useNavigationType } from 'react-router'
import { intentPrefetch, useIntent } from './intentPrefetch'
import { ResizeHandle } from './AppShell'
import { Button, IconButton, handledKey, Glyph, Icon, ignoreHotkey } from './ui'
import { useListSelection, type ListSelection } from './useListSelection'
import { selectRow, setUrlParams, useUrlHref, useUrlParams } from './urlParams'

export const phone = '(max-width: 700px)'
// The panel overlays the list here; the layout utilities below uses the same width and the same caps (85%, else 60%).
const overlay = '(max-width: 1100px)'

// The list's scroll position per history entry, so browser back returns to the same place.
const scrolled = new Map<string, number>()
// Set while a list that had focus on a row is replaced in the same commit (see the handoff effect). This relies on
// React running the old list's layout cleanup before the new list's layout mount within one commit.
let handoff = false

type PrefetchItem = (id: string) => Promise<unknown> | void

type RowProps<T> = { item: T; href?: string; selected: boolean; current?: boolean; picked?: boolean; tabbable: boolean; title: (item: T) => ReactNode; meta: (item: T) => ReactNode; prefetchItem?: PrefetchItem }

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

// The one Escape rule for a panel beside a list (ListDetail, the artifacts Finder's preview): `dismiss` closes the
// page's innermost layer and says whether it did. Menus, listboxes and dialogs handle the key before this window
// listener. Fields in the panel give Escape up; fields elsewhere keep it.
export function useDismissOnEscape(panel: RefObject<HTMLElement | null>, dismiss: () => boolean) {
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.isComposing || event.keyCode === 229) return
      if (panel.current?.contains(event.target as Node) ? handledKey(event) : ignoreHotkey(event)) return
      if (dismiss()) event.preventDefault()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  })
}

export type RowLocator = ReturnType<typeof useRowLocator>

// The one owner of finding a row: every focus path (Back, a closed panel, a row that left the list, show more, j/k, the
// tab stop) names an item id and finds its row by it.
function useRowLocator(ids: readonly string[], list: RefObject<HTMLElement | null>) {
  const row = (id: string) => list.current?.querySelector<HTMLElement>(`[data-id="${CSS.escape(id)}"]`)
  // The rows in item order, for ListMore, which focuses the first new row by position.
  const rows = useMemo(() => () => list.current?.querySelectorAll<HTMLElement>('[data-id]') ?? [], [])
  // Focuses the item's row and scrolls it into view; `still` keeps the scroll (a restored one). False when it has no row.
  const focus = (id: string | null | undefined, still = false) => {
    const target = id ? row(id) : undefined
    if (!target) return false
    target.focus({ preventScroll: true })
    if (!still) target.scrollIntoView({ block: 'nearest' })
    return true
  }
  // The last focused row, and whether focus is still in the list. A focused row that leaves (the feed, a delete) hands
  // focus to the item that took its place, else the one before it; a list replaced as a whole (no neighbor stays) does not.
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
    if (focused === undefined || !owns.current || ids.includes(focused)) return
    const at = previous.indexOf(focused)
    if (at < 0) return
    // The last row going leaves focus on the list column, not the page.
    if (!ids.length) list.current?.focus({ preventScroll: true })
    else focus([previous[at + 1], previous[at - 1]].find((id) => id !== undefined && ids.includes(id)), true)
  }, [ids])
  return {
    row, rows, focus, focused,
    onFocus: (event: FocusEvent) => {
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
const rowTarget = 'flex min-h-row min-w-row items-center gap-[10px] pl-gutter pr-3 text-fg font-mono text-(length:--text-base) no-underline [scroll-margin:var(--group-label-height)_0_calc(var(--spacing-row)*1.5)] after:absolute after:inset-0 focus-visible:outline-none focus-visible:after:focus-indicator focus-visible:after:-outline-offset-(--focus-ring-width) [&>.glyph:last-child:not(:first-child)]:ml-auto'
const Row = memo(function Row({ item, href, selected, current, picked, tabbable, title, meta, prefetchItem }: RowProps<{ id: string }>) {
  const observe = useMemo(() => prefetchItem && intentPrefetch(() => prefetchItem(item.id)), [prefetchItem, item.id])
  const intent = useIntent(observe)
  const marker = (current || picked) && <span className="pointer-events-none absolute start-0 top-[calc(var(--spacing-row)/2)] flex w-gutter -translate-y-1/2 justify-center [&>svg]:size-2" aria-hidden="true">{picked && <Glyph name="done" />}{current && <Glyph name="chevron" />}</span>
  return (
    // `current` marks the open row (as in single lists); `picked` marks a multi-selected row. Both can show at once.
    <li className="row relative grid grid-flow-col grid-cols-[minmax(13rem,1fr)] items-center min-h-row text-(length:--text-xs) [&>:not(a,.list-select-row)]:pointer-events-none [&>:last-child:not(a,.list-select-row)]:pr-gutter [@container(max-width:300px)]:[&>:nth-last-child(2):has(+.cell.time):not(a)]:pr-gutter" data-current={current || undefined} data-picked={picked || undefined}>
      {href === undefined
        ? <button {...intent} type="button" className={`list-select-row bg-transparent text-start [font:inherit] cursor-pointer touch-manipulation ${rowTarget}`} data-id={item.id} tabIndex={tabbable ? 0 : -1} aria-pressed={selected}>{marker}{title(item)}</button>
        : <a {...intent} className={rowTarget} href={href} data-id={item.id} tabIndex={tabbable ? 0 : -1} aria-current={current || undefined} aria-description={picked ? 'selected' : undefined}>{marker}{title(item)}</a>}
      {meta(item)}
    </li>
  )
}, (a, b) => a.href === b.href && a.selected === b.selected && a.current === b.current && a.picked === b.picked && a.tabbable === b.tabbable && a.prefetchItem === b.prefetchItem && sameFields(a.item, b.item)) as
  <T extends { id: string }>(props: RowProps<T>) => ReactNode

// A list of single-line rows. Selecting a row opens a peek panel beside it (the list takes the full
// width until then); on a phone the panel is a full-screen sheet.
// The selected row is `?id=` in the URL, next to the page's own params. Opening a row with a
// click adds a history entry; keyboard moves and closing replace it, so history is not flooded.
// Keys: up/down or j/k move, enter opens the row's href, escape closes the innermost layer (useDismissOnEscape).
// The panel's left edge resizes it (one width for every page). Browser back restores the list's scroll.
// The list is one tab stop (the selected row, else the last focused one, else the first), so tab goes from the list to the panel.
// With `group`, consecutive rows with the same group name sit under one sticky heading.
// `children` follow the rows in the list column (load more, errors). `busy` dims the rows while newer ones load; they cannot be chosen until then.
export function ListDetail<T extends { id: string }>({ items: input, title, meta, panel, renderDetail, href, link, group, renderGroupHeader, backLabel, backFocus, toolbar, children, prefetchItem, busy, ...selection }: {
  items: T[]
  title: (item: T) => ReactNode
  meta: (item: T) => ReactNode
  // Enter opens this: an app path in place, or an http(s) URL in a new tab. null does nothing.
  href: (item: T) => string | null
  // Where a click on the row goes instead of selecting it (a folder opens). Keys still select it.
  link?: (item: T) => string | null
  group?: (item: T) => string
  // A custom header also receives the first (empty) group when there are no rows.
  renderGroupHeader?: (name: string, rows: readonly T[], first: boolean) => ReactNode
  // Warm metadata through the page’s existing detail owner; never load a renderer here.
  prefetchItem?: PrefetchItem
  backLabel?: string
  backFocus?: RefObject<HTMLElement | null>
  toolbar?: ReactNode
  children?: ReactNode
  busy?: boolean
} & ListSelection & (
  // The item is undefined when `?id=` is not in the loaded rows (a later page, or deleted).
  { panel: (id: string, item: T | undefined) => ReactNode; renderDetail?: never } |
  // Replace the default panel presentation: the back bar, resize handle, and its dock slot.
  // Callers that need the agent action must supply it. ListDetail still owns panel navigation.
  { panel?: never; renderDetail: (id: string, dismiss: () => void) => ReactNode }
)) {
  const multiple = selection.selectionMode === 'multiple' ? selection : null
  const items = useMemo(() => {
    if (!multiple) return input
    const seen = new Set<string>()
    return input.filter(({ id }) => !seen.has(id) && !!seen.add(id))
  }, [input, !!multiple])
  const ids = useMemo(() => items.map(({ id }) => id), [items])
  const params = useUrlParams()
  const urlHref = useUrlHref()
  const navigate = useNavigate()
  const { key } = useLocation()
  const navigation = useNavigationType()
  const selected = params.get('id')
  const dockSlot = useContext(PreviewDockSlot)
  // Fast or repeated keys arrive before the URL change renders: move from the last chosen row.
  const chosen = useRef(selected)
  chosen.current = selected
  const root = useRef<HTMLDivElement>(null)
  const list = useRef<HTMLDivElement>(null)
  const locator = useRowLocator(ids, list)
  const { row } = locator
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

  const replace = (id: string | null) => void setUrlParams(selectRow(params, id))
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
  useLayoutEffect(() => {
    const previous = shown.current
    shown.current = selected
    const onPhone = window.matchMedia(phone).matches
    if (selected) {
      row(selected)?.scrollIntoView({ block: 'nearest' })
      if (onPhone) side.current?.focus({ preventScroll: true })
    } else if (previous && (onPhone || document.activeElement === document.body || document.activeElement === list.current)) {
      if (locator.focus(previous)) return
      if (backFocus?.current) backFocus.current.focus()
      // With renderDetail, backLabel still identifies the back owner for focus return even without the default bar; /agent relies on it.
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
  // A linked row that arrives with a later page comes into view then.
  const listed = !!selected && items.some(({ id }) => id === selected)
  useEffect(() => { if (listed) row(chosen.current!)?.scrollIntoView({ block: 'nearest' }) }, [listed])

  // One Escape closes one layer, innermost first: the multi-selection, then the panel.
  useDismissOnEscape(side, () => bulk.clear() || dismissPanel())
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement
      if (listSkips(event, side.current) || busy) return
      const step = { ArrowDown: 1, j: 1, ArrowUp: -1, k: -1 }[event.key]
      if (multiple) {
        // Keys on the list are bulk.keyDown's. From inside the open panel, j/k show the next row in it, as in single lists.
        const from = chosen.current ? ids.indexOf(chosen.current) : -1
        if (!multiple.openOnClick || !step || from < 0 || !side.current?.contains(target)) return
        event.preventDefault()
        const next = ids[Math.min(Math.max(from + step, 0), ids.length - 1)]
        followRow(next)
        locator.focus(next)
        return
      }
      const index = items.findIndex(({ id }) => id === chosen.current)
      if (event.key === 'Enter') {
        if (!(target instanceof Node) || !list.current?.contains(target)) return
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
  useLayoutEffect(() => {
    const column = list.current
    if (!column) return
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

  // Back or forward to an entry this list was showing: return to its scroll and focus the selected row.
  useLayoutEffect(() => {
    const saved = scrolled.get(key)
    if (navigation === 'POP' && saved !== undefined && list.current) {
      list.current.scrollTop = saved
      if (selected && !(backLabel && window.matchMedia(phone).matches)) locator.focus(selected, true)
    }
    return () => void scrolled.set(key, top.current)
  }, [key])

  // Follow a plain click on a row link in place; modified clicks keep the browser's new tab or window.
  // The open row again (a click or Enter) adds no history entry.
  const openRow = (id: string) => { if (id !== selected) void setUrlParams(selectRow(params, id), { push: true }) }
  // With the panel open, j/k show the next row in it, as in single lists; the move replaces the history entry.
  const followRow = (id: string) => { chosen.current = id; replace(id) }
  // While busy the rows are stale: Enter on a focused one does nothing, like a click (the rows take no pointer events).
  const follow = (event: MouseEvent) => {
    if (busy) return event.preventDefault()
    const target = event.target as Element
    if (multiple) {
      const id = target.closest<HTMLElement>('.rows [data-id]')?.dataset.id
      if (id !== undefined && !event.defaultPrevented) bulk.selectMode(event, id, () => openRow(id))
      return
    }
    const row = target.closest<HTMLAnchorElement>('a[data-id]')
    if (!row || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
    event.preventDefault()
    const item = items.find(({ id }) => id === row.dataset.id)
    // A row with its own link (a folder) goes there; any other row opens here, with the search typed so far.
    const to = item && link?.(item)
    if (to) navigate(to, { preventScrollReset: true })
    else void setUrlParams(selectRow(params, row.dataset.id!), { push: true })
  }
  const select = (id: string) => urlHref(selectRow(params, id))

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

  return (
    <div ref={root} className={`list-detail grid grid-cols-[minmax(0,1fr)] items-start ${selected ? 'open [@media(min-width:1101px)]:[--panel-w:clamp(40rem,var(--panel-width,clamp(40rem,60%,56rem)),min(56rem,70%))] [@media(min-width:1101px)]:grid-cols-[minmax(0,1fr)_var(--panel-w)] [@media(min-width:701px)_and_(max-width:1100px)]:[--panel-w:clamp(320px,var(--panel-width,min(36rem,85%)),85%)] [@media(min-width:701px)_and_(max-width:1100px)]:[&>*]:[grid-area:1/1]' : ''}`}>
      <div ref={list} className="list-column relative @container [overflow-anchor:none] overscroll-contain focus:outline-none aria-busy:[&_.rows]:opacity-55 aria-busy:[&_.row]:pointer-events-none [@media(min-width:701px)_and_(max-width:1100px)]:[.open>&]:box-border [@media(min-width:701px)_and_(max-width:1100px)]:[.open>&]:pr-(--panel-w) [@media(min-width:1101px)]:[.open>&]:[grid-area:1/1]" tabIndex={-1} onClick={follow} aria-busy={busy || undefined}
        onFocus={locator.onFocus} onBlur={locator.onBlur}
        onPointerDown={bulk.onPointerDown} onPointerMove={bulk.onPointerMove} onPointerUp={bulk.stopPress}
        onPointerCancel={bulk.stopPress} onContextMenu={bulk.onContextMenu}
        onKeyDown={multiple ? (event) => bulk.keyDown(event, openRow, multiple.openOnClick && chosen.current ? followRow : undefined) : undefined} onScroll={(event) => { top.current = event.currentTarget.scrollTop }}>
        {toolbar}
        {!multiple?.openOnClick && bulk.bar}
        {(renderGroupHeader && !groups.length ? [['', []] as [string, T[]]] : groups).map(([name, rows], index) => (
          <section key={index} className={group && index > 0 ? 'mt-2' : undefined}>
            {renderGroupHeader ? renderGroupHeader(name, rows, index === 0) : group && <h2 className="group-label sticky top-0 z-[2] m-0 box-border flex h-(--group-label-height) items-center gap-2 bg-canvas px-gutter font-mono text-2xs font-normal text-muted">{name}</h2>}
            {/* While busy the rows take no pointer events, so a press lands here: keep focus where it was. */}
            <ul className="rows m-0 list-none p-0" onMouseDown={busy ? (event) => event.preventDefault() : undefined}>
              {rows.map((item) => (
                <Row key={item.id} item={item} href={multiple && !multiple.openOnClick ? undefined : link?.(item) ?? select(item.id)}
                  selected={bulk.ids ? bulk.ids.has(item.id) : item.id === selected} current={item.id === selected} picked={bulk.ids?.has(item.id)}
                  tabbable={item.id === tabbable} title={title} meta={meta} prefetchItem={prefetchItem} />
              ))}
            </ul>
          </section>
        ))}
        <ListRows value={locator.rows}>{children}</ListRows>
      </div>
      {/* A list whose rows open on click keeps its bar under the list (the layout utilities below), so it never covers a row or the scroll end. */}
      {multiple?.openOnClick && bulk.bar}
      {selected && !renderDetail && (
        <ResizeHandle name="panel" label="resize preview" edge="left" min={320}
          max={() => (root.current?.clientWidth ?? 0) * (window.matchMedia(overlay).matches ? 0.85 : 0.6)} column={() => side.current} />
      )}
      {selected && (
        <section ref={side} className="detail-panel box-border overflow-auto overscroll-contain border-l border-line-soft bg-canvas [--sticky-bar:0px] [--sticky-tabs:0px] scroll-pt-[calc(var(--sticky-bar)+var(--sticky-tabs)+8px)] focus:outline-none [&_h2]:m-0 [&_h2]:mb-[.35rem] [&_h2]:text-(length:--text-lg) [&_h2]:tracking-[-.01em] [@media(min-width:701px)]:h-full [@media(min-width:701px)_and_(max-width:1100px)]:z-[3] [@media(min-width:701px)_and_(max-width:1100px)]:w-(--panel-w) [@media(min-width:701px)_and_(max-width:1100px)]:justify-self-end [@media(min-width:701px)_and_(max-width:1100px)]:border-l-0 [@media(min-width:701px)_and_(max-width:1100px)]:shadow-pop [@media(min-width:1101px)]:[grid-area:1/2] [@media(max-width:700px)]:fixed [@media(max-width:700px)]:inset-0 [@media(max-width:700px)]:z-(--layer-sheet) [@media(max-width:700px)]:border-l-0 [@media(max-width:700px)]:[--sticky-bar:calc(var(--spacing-target-coarse)+24px)] [@media(max-width:700px)]:pt-[env(safe-area-inset-top)] [@media(max-width:700px)]:pb-[env(safe-area-inset-bottom)] [@media(max-width:700px)]:[:root:has(&)_body]:overflow-hidden" aria-label="preview" tabIndex={-1} onFocus={nameByTitle}>
          {!renderDetail && <div className={`panel-bar relative top-0 z-[1] flex h-10 items-center ${backLabel ? 'justify-start px-[18px] [@media(max-width:700px)]:px-[6px]' : 'justify-end px-4 [@media(max-width:700px)]:px-1'} has-[.agent-shell-trigger]:justify-between [@media(max-width:700px)]:sticky [@media(max-width:700px)]:box-border [@media(max-width:700px)]:h-(--sticky-bar) [@media(max-width:700px)]:bg-canvas [@media(max-width:700px)]:pt-2`}>
            {backLabel ? <Button className="ghost" onClick={dismissPanel}><span aria-hidden="true">←</span> {backLabel}</Button>
              : <IconButton className="focus-visible:-outline-offset-2" aria-label="close preview" title="close (esc)"
                onClick={dismissPanel}><Icon name="close" /></IconButton>}
            {dockSlot && <div ref={dockSlot} />}
          </div>}
          <div className="panel-body px-7 pb-10 [@media(max-width:700px)]:px-4 [@media(max-width:700px)]:pb-8 [@media(min-width:701px)]:[&>.event-kind:first-child]:min-h-7 [@media(min-width:701px)]:[&>.event-kind:first-child]:-mt-[34px] [@media(min-width:701px)]:[&>.event-kind:first-child]:pr-9">{renderDetail ? renderDetail(selected, dismissPanel) : panel(selected, items.find(({ id }) => id === selected))}</div>
        </section>
      )}
    </div>
  )
}

// The focusable rows of the list a ListMore loads into, in order. ListDetail provides its rows; another list wraps its
// ListMore in `<ListRows value={...}>`.
export const ListRows = createContext<() => ArrayLike<HTMLElement>>(() => [])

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
    const all = rows()
    // No new row: focus stays on the button, or moves to the last row once the button has gone.
    if (!failed && (active === button.current || active === document.body)) (all[shown] ?? (active === document.body ? all[all.length - 1] : undefined))?.focus()
  }, [busy])
  if (more === 'done') return null
  return (
    <p className="list-note list-more m-0 px-gutter py-3 flex flex-wrap items-center gap-2.5">
      {failed && <span role="alert">{more}</span>}
      <Button ref={button} className="ghost" busy={busy} onClick={() => {
        resume.current = rows().length
        onLoad()
      }}>{busy ? loading : failed ? 'retry' : label}</Button>
      {children}
    </p>
  )
}
