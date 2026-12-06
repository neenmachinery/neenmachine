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
  useLayoutEffect(() => {
    if (!ids?.size) return
    const loaded = new Set(order)
    const remaining = [...ids].filter((id) => loaded.has(id))
    if (remaining.length !== ids.size) setIds(new Set(remaining))
  }, [order, ids, setIds])
  const tabbable = focused !== undefined && order.includes(focused) ? focused : order[0]
  const ownsFocus = useRef(false)
  const focus = (id: string) => {
    const target = row(id)
    target?.focus({ preventScroll: true })
    if (target) target.scrollIntoView({ block: 'nearest' })
    else reveal(id, () => row(id)?.focus({ preventScroll: true }))
  }
  useLayoutEffect(() => {
    if (mode && ownsFocus.current && tabbable && document.activeElement === document.body) focus(tabbable)
  })
  const change = (gesture: SelectionGesture) => {
    if (!ids) return
    const next = selectRows({ anchor: anchor.current, ids }, order, gesture)
    anchor.current = next.anchor
    setIds(next.ids)
  }
  const clear = () => {
    change({ type: 'clear' })
    setSelecting(false)
  }
  useLayoutEffect(() => {
    if (!selecting && !ids?.size) return
    const escape = (event: globalThis.KeyboardEvent) => {
      if (event.key !== 'Escape' || event.isComposing || (event.target as Element)?.closest?.('.dialog, [role=listbox], [role=menu]')) return
      event.preventDefault()
      event.stopImmediatePropagation()
      clear()
    }
    window.addEventListener('keydown', escape, true)
    return () => window.removeEventListener('keydown', escape, true)
  })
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
    const virtualClick = event.detail === 0
    change({ type: 'row', id, range: event.shiftKey, toggle: selecting || event.ctrlKey || event.metaKey || (!mode?.openOnClick && virtualClick) })
    focus(id)
  }
  const keyDown = (event: KeyboardEvent, open: (id: string) => void) => {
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
    const key = event.key.toLowerCase()
    if (key === 'x') {
      event.preventDefault()
      change({ type: 'row', id, toggle: true })
      return
    }
    const step = key === 'arrowdown' || key === 'j' ? 1 : key === 'arrowup' || key === 'k' ? -1 : 0
    if (!step) return
    const index = order.indexOf(id)
    if (index < 0) return
    event.preventDefault()
    if (event.shiftKey) change({ type: 'arrow', from: id, step })
    focus(order[Math.max(0, Math.min(order.length - 1, index + step))])
  }
  const matching = mode?.allMatching
  const canSelectMatching = matching && ids && ids.size < matching.count && order.length > 0 && order.every((id) => ids.has(id))
  const bar = mode && ids && (order.length > 0 || !mode.openOnClick) && (
    <div className="list-bulk" role="group" aria-label="selection">
      <Button aria-pressed={selecting} onClick={() => setSelecting(!selecting)}>select</Button>
      <span role="status">{ids.size.toLocaleString('en-US')} selected</span>
      {ids.size > 0 && <Button onClick={(event) => {
        clear()
        if (tabbable) focus(tabbable)
        else event.currentTarget.closest('.list-bulk')?.querySelector('button')?.focus()
      }}>clear</Button>}
      {canSelectMatching && <Button onClick={() => {
        matching.select()
        if (tabbable) focus(tabbable)
      }}>select all {matching.count.toLocaleString('en-US')} matching</Button>}
      {ids.size > 0 && mode.bulkActions?.(ids)}
    </div>
  )
  return {
    bar, ids, tabbable, selectMode, keyDown, onPointerDown, stopPress,
    onPointerMove: (event: PointerEvent) => {
      if (press.current && Math.hypot(event.clientX - press.current.x, event.clientY - press.current.y) > 10) stopPress()
    },
    onContextMenu: (event: MouseEvent) => { if (press.current || held.current) event.preventDefault() },
    onFocus: (event: React.FocusEvent) => {
      const id = (event.target as HTMLElement).dataset.id
      ownsFocus.current = id !== undefined
      if (id !== undefined) setFocused(id)
    },
    onBlur: (event: React.FocusEvent) => {
      if (event.relatedTarget) ownsFocus.current = false
    },
  }
}
