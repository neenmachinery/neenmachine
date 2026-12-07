import { type KeyboardEvent, type MouseEvent, type PointerEvent, type ReactNode, useLayoutEffect, useRef, useState } from 'react'
import { selectRows, type SelectionGesture } from './listSelection'
import { Button, composing, typing, underModal } from './ui'

export type ListSelection = {
  selectionMode?: 'single'
  selectedIds?: never
  onSelectedIdsChange?: never
  allMatching?: never
  bulkActions?: never
} | {
  selectionMode: 'multiple'
  selectedIds?: ReadonlySet<string>
  onSelectedIdsChange?: (ids: ReadonlySet<string>) => void
  // The caller owns committing the matching set. Loaded selection never calls this.
  allMatching?: { count: number; select: () => void }
  openOnClick?: boolean
  bulkActions?: (ids: ReadonlySet<string>) => ReactNode
}

type Multiple = Extract<ListSelection, { selectionMode: 'multiple' }>
export function useListSelection(mode: Multiple | null, order: readonly string[], row: (id: string) => HTMLElement | null | undefined, reveal: (id: string, done: () => void) => void) {
  const anchor = useRef<string | null>(null)
  const [selecting, setSelecting] = useState(false)
  const [focused, setFocused] = useState<string>()
  const [local, setLocal] = useState<ReadonlySet<string>>(new Set())
  const ids = mode && (mode.selectedIds ?? local)
  const setIds = mode?.onSelectedIdsChange ?? setLocal
  // Only the hook's own selection follows the rows; a controlled caller decides what to keep (artifacts keeps off-screen picks).
  // Rows that left the list (the feed) are named in the bar until the selection next changes.
  const [left, setLeft] = useState(0)
  useLayoutEffect(() => {
    if (!local.size) return
    const loaded = new Set(order)
    const remaining = [...local].filter((id) => loaded.has(id))
    if (remaining.length === local.size) return
    setLocal(new Set(remaining))
    setLeft((count) => count + local.size - remaining.length)
  }, [order, local])
  const tabbable = focused !== undefined && order.includes(focused) ? focused : order[0]
  const ownsFocus = useRef(false)
  const focus = (id: string) => {
    const target = row(id)
    target?.focus({ preventScroll: true })
    if (target) target.scrollIntoView({ block: 'nearest' })
    else reveal(id, () => row(id)?.focus({ preventScroll: true }))
  }
  // Focus that fell to the body returns only to a row on screen, without scrolling: a virtual list drops rows the
  // reader scrolled away from, and pulling the list back to them would undo the scroll.
  const refocus = (id: string) => row(id)?.focus({ preventScroll: true })
  // A focused row deleted elsewhere (the feed) hands focus to the row that took its place, or the one before it.
  // Runs on the new order, not on a focus loss: a virtual list removes the old row in a later render of its own.
  const focusedAt = useRef(0)
  useLayoutEffect(() => {
    if (focused === undefined || !ownsFocus.current || !order.length) return
    const index = order.indexOf(focused)
    if (index >= 0) focusedAt.current = index
    else refocus(order[Math.min(focusedAt.current, order.length - 1)])
  }, [order])
  useLayoutEffect(() => {
    if (mode && ownsFocus.current && tabbable && document.activeElement === document.body) refocus(tabbable)
  })
  const change = (gesture: SelectionGesture) => {
    if (!ids) return
    const next = selectRows({ anchor: anchor.current, ids }, order, gesture)
    anchor.current = next.anchor
    setIds(next.ids)
    setLeft(0)
  }
  // Leaves select mode and drops the selection. ListDetail's Escape owner calls it before closing the panel.
  // Focus in the bar (whose actions go away) moves to the focused row, else to the bar's first button.
  const clear = () => {
    if (!selecting && !ids?.size) return false
    const bar = document.activeElement?.closest('.list-bulk')
    change({ type: 'clear' })
    setSelecting(false)
    if (bar && tabbable) focus(tabbable)
    else (bar?.closest<HTMLElement>('.list-column') ?? bar?.querySelector('button'))?.focus()
    return true
  }
  const press = useRef<{ timer: ReturnType<typeof setTimeout>; x: number; y: number; id: string }>(null)
  const held = useRef<string | null>(null)
  const stopPress = () => { if (press.current) clearTimeout(press.current.timer); press.current = null }
  useLayoutEffect(() => stopPress, [])
  const onPointerDown = (event: PointerEvent) => {
    stopPress()
    held.current = null
    const id = (event.target as Element).closest<HTMLElement>('[data-id]')?.dataset.id
    if (!mode?.openOnClick || !id || !event.isPrimary || event.pointerType !== 'touch') return
    press.current = { id, x: event.clientX, y: event.clientY, timer: setTimeout(() => {
      if (!row(id)) return
      held.current = id
      setSelecting(true)
      change({ type: 'row', id, toggle: !ids?.has(id) })
    }, 500) }
  }
  const selectMode = (event: MouseEvent, id: string, open: () => void) => {
    if (held.current === id) { held.current = null; event.preventDefault(); return }
    if (event.altKey) return
    if (mode?.openOnClick) {
      event.preventDefault()
      if (!selecting && !event.ctrlKey && !event.metaKey && !event.shiftKey) { open(); return }
    }
    // A list without open-on-click is always selecting: a click or tap adds or removes the row; shift selects a range.
    change({ type: 'row', id, range: event.shiftKey, toggle: selecting || event.ctrlKey || event.metaKey || !mode?.openOnClick })
    focus(id)
  }
  // `follow` keeps an open panel on the focused row as j/k move (open-on-click lists, outside select mode).
  const keyDown = (event: KeyboardEvent, open: (id: string) => void, follow?: (id: string) => void) => {
    if (event.defaultPrevented || composing(event) || typing(event.nativeEvent) || underModal() || event.altKey) return
    const target = event.target as HTMLElement
    const id = target.dataset.id ?? (target === event.currentTarget ? tabbable : undefined)
    if (!id) return
    if ((event.metaKey || event.ctrlKey) && !event.shiftKey && event.key.toLowerCase() === 'a') {
      event.preventDefault()
      change({ type: 'loaded' })
      return
    }
    if (event.metaKey || event.ctrlKey) return
    if (event.key === 'Enter' && !selecting) {
      event.preventDefault()
      open(id)
      return
    }
    // Shift+J is `J`: letters match in lower case, named keys as they are.
    const key = event.key.length === 1 ? event.key.toLowerCase() : event.key
    if (key === 'x') {
      event.preventDefault()
      change({ type: 'row', id, toggle: true })
      return
    }
    const step = ({ ArrowDown: 1, j: 1, ArrowUp: -1, k: -1 } as Record<string, 1 | -1 | undefined>)[key]
    if (!step) return
    const index = order.indexOf(id)
    if (index < 0) return
    event.preventDefault()
    const next = order[Math.max(0, Math.min(order.length - 1, index + step))]
    if (event.shiftKey) change({ type: 'arrow', from: id, step })
    else if (!selecting) follow?.(next)
    focus(next)
  }
  const matching = mode?.allMatching
  const canSelectMatching = matching && ids && ids.size < matching.count && order.length > 0 && order.every((id) => ids.has(id))
  const bar = mode && ids && (order.length > 0 || !mode.openOnClick) && (
    // An empty bar of an open-on-click list is for touch only: style.css hides it on fine pointers.
    <div className="list-bulk" role="group" aria-label="selection" data-idle={mode.openOnClick && !selecting && !ids.size && !left ? '' : undefined}>
      {/* Leaving select mode drops the selection, as Escape does, so no hidden selection remains. */}
      {mode.openOnClick && <Button aria-pressed={selecting} onClick={() => { if (selecting) clear(); else setSelecting(true) }}>select</Button>}
      <span role="status">{ids.size.toLocaleString('en-US')} selected{left > 0 && `, ${left.toLocaleString('en-US')} left this list`}</span>
      {ids.size > 0 && <Button onClick={clear}>clear</Button>}
      {canSelectMatching && <Button onClick={() => {
        matching.select()
        if (tabbable) focus(tabbable)
      }}>select all {matching.count.toLocaleString('en-US')} matching</Button>}
      {ids.size > 0 && mode.bulkActions?.(ids)}
    </div>
  )
  return {
    bar, ids, tabbable, clear, selectMode, keyDown, onPointerDown, stopPress,
    onPointerMove: (event: PointerEvent) => {
      if (press.current && Math.hypot(event.clientX - press.current.x, event.clientY - press.current.y) > 10) stopPress()
    },
    onContextMenu: (event: MouseEvent) => { if (press.current || held.current) event.preventDefault() },
    onFocus: (event: React.FocusEvent) => {
      const id = (event.target as HTMLElement).dataset.id
      ownsFocus.current = id !== undefined
      if (id === undefined) return
      setFocused(id)
      focusedAt.current = Math.max(0, order.indexOf(id))
    },
    onBlur: (event: React.FocusEvent) => {
      if (event.relatedTarget) ownsFocus.current = false
    },
  }
}
