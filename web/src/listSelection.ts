export type Selection = { ids: ReadonlySet<string>; anchor: string | null }

export type SelectionGesture =
  | { type: 'row'; id: string; toggle?: boolean; range?: boolean }
  | { type: 'arrow'; from: string; step: -1 | 1 }
  | { type: 'loaded' }
  | { type: 'clear' }

// The anchor belongs to an item, not an index. If filtered out, use the current focus
// for the gesture without forgetting the anchor when it reappears.
export function selectRows(state: Selection, order: readonly string[], gesture: SelectionGesture): Selection {
  if (gesture.type === 'clear') return { ids: new Set(), anchor: null }
  if (gesture.type === 'loaded') return { ids: new Set(order), anchor: state.anchor }
  const { anchor, ids } = state
  if (gesture.type === 'row' && !gesture.range) {
    if (!gesture.toggle) return { ids: new Set([gesture.id]), anchor: gesture.id }
    const next = new Set(ids)
    if (!next.delete(gesture.id)) next.add(gesture.id)
    return { ids: next, anchor: gesture.id }
  }
  const from = gesture.type === 'arrow' ? gesture.from : gesture.id
  const index = order.indexOf(from)
  if (index < 0) return state
  const end = gesture.type === 'arrow' ? Math.max(0, Math.min(order.length - 1, index + gesture.step)) : index
  const start = anchor === null ? -1 : order.indexOf(anchor)
  const at = start < 0 ? index : start
  return { ids: new Set(order.slice(Math.min(at, end), Math.max(at, end) + 1)), anchor: anchor ?? from }
}
