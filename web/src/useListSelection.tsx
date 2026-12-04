import { type KeyboardEvent, type MouseEvent, type ReactNode, useLayoutEffect, useRef, useState } from 'react'
import { selectRows, type SelectionGesture } from './listSelection'
import { Button } from './ui'

export type ListSelection = {
  selectionMode?: 'single'
  selectedIds?: never
  onSelectedIdsChange?: never
  allMatching?: never
  bulkActions?: never
} | {
  selectionMode: 'multiple'
  selectedIds: ReadonlySet<string>
  onSelectedIdsChange: (ids: ReadonlySet<string>) => void
  // The caller owns committing the matching set. Loaded selection never calls this.
  allMatching?: { count: number; select: () => void }
  bulkActions?: (ids: ReadonlySet<string>) => ReactNode
}

type Multiple = Extract<ListSelection, { selectionMode: 'multiple' }>
export function useListSelection(mode: Multiple | null, order: readonly string[], row: (id: string) => HTMLElement | null | undefined) {
  const anchor = useRef<string | null>(null)
  const [selecting, setSelecting] = useState(false)
  const [focused, setFocused] = useState<string>()
  const ids = mode?.selectedIds
  const tabbable = focused !== undefined && order.includes(focused) ? focused : order[0]
  const ownsFocus = useRef(false)
  const focus = (id: string) => {
    const target = row(id)
    target?.focus({ preventScroll: true })
    target?.scrollIntoView({ block: 'nearest' })
  }
  useLayoutEffect(() => {
    if (mode && ownsFocus.current && tabbable && document.activeElement === document.body) focus(tabbable)
  })
  const change = (gesture: SelectionGesture) => {
    if (!mode) return
    const next = selectRows({ anchor: anchor.current, ids: mode.selectedIds }, order, gesture)
    anchor.current = next.anchor
    mode.onSelectedIdsChange(next.ids)
  }
  const clear = () => {
    change({ type: 'clear' })
    setSelecting(false)
  }
  useLayoutEffect(() => {
    if (!selecting && !ids?.size) return
    const escape = (event: globalThis.KeyboardEvent) => {
      if (event.key !== 'Escape' || event.isComposing) return
      event.preventDefault()
      event.stopImmediatePropagation()
      clear()
    }
    window.addEventListener('keydown', escape, true)
    return () => window.removeEventListener('keydown', escape, true)
  })
  const selectMode = (event: MouseEvent, id: string) => {
    if (event.altKey) return
    const virtualClick = event.detail === 0
    change({ type: 'row', id, range: event.shiftKey, toggle: selecting || event.ctrlKey || event.metaKey || virtualClick })
    focus(id)
  }
  const keyDown = (event: KeyboardEvent, open: (id: string) => void) => {
    if (event.defaultPrevented || event.nativeEvent.isComposing || event.altKey) return
    const target = event.target as HTMLElement
    const id = target.dataset.id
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
    const step = event.key === 'ArrowDown' ? 1 : event.key === 'ArrowUp' ? -1 : 0
    if (!step) return
    const index = order.indexOf(id)
    if (index < 0) return
    event.preventDefault()
    if (event.shiftKey) change({ type: 'arrow', from: id, step })
    focus(order[Math.max(0, Math.min(order.length - 1, index + step))])
  }
  const matching = mode?.allMatching
  const canSelectMatching = matching && ids && ids.size < matching.count && order.length > 0 && order.every((id) => ids.has(id))
  const bar = mode && ids && (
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
    bar, ids, tabbable, selectMode, keyDown,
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
