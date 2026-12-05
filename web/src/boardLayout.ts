import { composeCluster, enclosing, type ComposeContext, type ComposeRequest } from "./boardCompositor"

export type SemanticItem =
  | { kind: 'node'; id: string; label: string; shape: 'box' | 'ellipse' | 'diamond' | 'database'; parent: string }
  | { kind: 'text'; id: string; text: string; parent: string }
  | { kind: 'container'; id: string; label: string; direction: 'right' | 'down'; parent: string }
  | { kind: 'group'; id: string; label: string; members: string[] }
  | { kind: 'connection'; id: string; from: string; to: string; label?: string }
export type SemanticDocument = { format: 'board/v1'; items: SemanticItem[] }
export type LayoutItem = { id: string; kind: SemanticItem['kind']; x: number; y: number; width: number; height: number; points?: [number, number][] }
export type LocalLayout = { warning?: { detail: string; recovery: string }; elements?: Record<string, unknown>[]; anchor?: { x: number; y: number } | null; items: LayoutItem[]; bounds: { min_x: number; min_y: number; max_x: number; max_y: number } | null }

export async function layoutBoard(document: SemanticDocument, context: ComposeContext = { neighbors: [] }, boardId = 'board'): Promise<LocalLayout> {
  if (!document.items.length) return { anchor: null, items: [], bounds: null }
  const request: ComposeRequest = {
    id: boardId,
    pattern: document.items.some(item => item.kind === 'connection') ? 'flow' : 'cluster',
    items: document.items.map(item => {
      if (item.kind === 'connection' || item.kind === 'group') return item
      const parent = item.parent === 'root' ? undefined : item.parent
      if (item.kind === 'text') return { ...item, parent }
      if (item.kind === 'container') return { id: item.id, kind: item.kind, text: item.label, parent, pattern: item.direction === 'right' ? 'flow' : 'stack', horizontal: item.direction === 'right' }
      return { id: item.id, kind: item.kind, text: item.label, parent, shape: item.shape === 'box' || item.shape === 'database' ? 'rectangle' : item.shape }
    }),
  }
  const result = await composeCluster(request, context)
  const names = new Map(await Promise.all(result.elements.map(async e => {
    const { semanticId, part } = e.customData.board
    const bytes = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(`${boardId}\0${semanticId}\0${part}`))
    const digest = [...new Uint8Array(bytes)].slice(0, 20).map(byte => byte.toString(16).padStart(2, '0')).join('')
    return [e.id, `__nm_board_agent__${digest}`] as const
  })))
  const elements = result.elements.map(e => {
    const { semanticId, part } = e.customData.board
    const output: Record<string, unknown> = {
      ...e, id: names.get(e.id), locked: true, customData: { board: { owner: 'agent', semanticId, role: part } },
      frameId: e.frameId && names.get(e.frameId),
      groupIds: e.groupIds.map(id => id.replace(':', '_')),
      boundElements: e.boundElements.map(bound => ({ ...bound, id: names.get(bound.id) })),
    }
    if (e.containerId) output.containerId = names.get(e.containerId as string)
    for (const key of ['startBinding', 'endBinding']) if (e[key]) {
      const binding = e[key] as { elementId: string }
      output[key] = { ...binding, elementId: names.get(binding.elementId) }
    }
    return output
  })
  const items: LayoutItem[] = document.items.map(item => {
    const matches = result.elements.filter(e => item.kind === 'group'
      ? item.members.includes(e.customData.board.semanticId) : e.customData.board.semanticId === item.id)
    const arrow = matches.find(e => e.type === 'arrow' && item.kind === 'connection')
    const points = arrow ? (arrow.points as [number, number][]).map(([x, y]): [number, number] => [x + arrow.x, y + arrow.y]) : undefined
    const geometry = enclosing(matches.flatMap(e => e === arrow ? points!.map(([x, y]) => ({ x, y, width: 0, height: 0 })) : [e]))
    return { id: item.id, kind: item.kind, ...geometry, ...(points && { points }) }
  })
  const bounds = result.bounds!
  return { items, elements, anchor: { x: bounds.x, y: bounds.y }, bounds: { min_x: bounds.x, min_y: bounds.y, max_x: bounds.x + bounds.width, max_y: bounds.y + bounds.height } }
}
