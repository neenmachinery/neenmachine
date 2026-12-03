import ELK from 'elkjs/lib/elk.bundled.js'

export type SemanticItem =
  | { kind: 'node'; id: string; label: string; shape: 'box' | 'ellipse' | 'diamond' | 'database'; parent: string }
  | { kind: 'text'; id: string; text: string; parent: string }
  | { kind: 'container'; id: string; label: string; direction: 'right' | 'down'; parent: string }
  | { kind: 'group'; id: string; label: string; members: string[] }
  | { kind: 'connection'; id: string; from: string; to: string; label?: string }
export type SemanticDocument = { format: 'board/v1'; items: SemanticItem[] }
export type LayoutItem = { id: string; kind: SemanticItem['kind']; x: number; y: number; width: number; height: number; points?: [number, number][] }
export type LocalLayout = { items: LayoutItem[]; bounds: { min_x: number; min_y: number; max_x: number; max_y: number } | null }

type ElkNode = { id: string; x?: number; y?: number; width?: number; height?: number; children?: ElkNode[]; edges?: ElkEdge[]; layoutOptions?: Record<string, string> }
type ElkEdge = { id: string; sources: string[]; targets: string[]; sections?: { startPoint: Point; bendPoints?: Point[]; endPoint: Point }[] }
type Point = { x: number; y: number }

const elk = new ELK()
const round = (value: number | undefined): number => {
  if (value === undefined || !Number.isFinite(value)) throw new Error('ELK returned non-finite geometry')
  return Math.round(value)
}
const FONT_SIZE = 20
// Pinned Noto Sans v2.015 metrics; layout must bound the repository font, not a host font.
const MAXIMUM_HORIZONTAL_ADVANCE = 2840
const UNITS_PER_EM = 1000
const MAX_GLYPH_WIDTH = Math.ceil(MAXIMUM_HORIZONTAL_ADVANCE * FONT_SIZE / UNITS_PER_EM)

function textSize(value: string): { width: number; height: number } {
  const lines = value.split('\n').map(line => line.replaceAll('\t', '    '))
  return {
    width: Math.max(96, 32 + Math.max(...lines.map(line => [...line].length)) * MAX_GLYPH_WIDTH),
    height: Math.max(40, lines.length * 30 + 24),
  }
}

function graph(document: SemanticDocument): ElkNode {
  const children = new Map<string, ElkNode[]>([['root', []]])
  for (const item of document.items) if (item.kind === 'container') children.set(item.id, [])
  for (const item of document.items) {
    if (item.kind !== 'node' && item.kind !== 'text' && item.kind !== 'container') continue
    const parent = item.parent
    const label: string = item.kind === 'text' ? item.text : item.label
    const size = textSize(label)
    const node: ElkNode = item.kind === 'container'
      ? { id: item.id, children: children.get(item.id), width: size.width, height: Math.max(72, size.height), layoutOptions: options(item.direction) }
      : { id: item.id, width: size.width, height: item.kind === 'text' ? size.height : Math.max(72, size.height) }
    children.get(parent)!.push(node)
  }
  const edges = document.items.filter((item): item is Extract<SemanticItem, { kind: 'connection' }> => item.kind === 'connection').map(item => ({ id: item.id, sources: [item.from], targets: [item.to] }))
  return {
    id: 'root',
    children: children.get('root'),
    edges,
    layoutOptions: {
      ...options('right'),
      'elk.json.edgeCoords': 'ROOT',
      'elk.json.shapeCoords': 'ROOT',
    },
  }
}

function options(direction: 'right' | 'down'): Record<string, string> {
  return {
    'elk.algorithm': 'layered',
    'elk.direction': direction === 'right' ? 'RIGHT' : 'DOWN',
    'elk.edgeRouting': 'ORTHOGONAL',
    'elk.spacing.nodeNode': '48',
    'elk.layered.spacing.nodeNodeBetweenLayers': '72',
    'elk.padding': '[top=48,left=32,bottom=32,right=32]',
    'elk.layered.considerModelOrder.strategy': 'NODES_AND_EDGES',
    'elk.layered.crossingMinimization.forceNodeModelOrder': 'true',
  }
}

function collect(node: ElkNode, kinds: Map<string, SemanticItem['kind']>, output: LayoutItem[]): void {
  for (const child of node.children ?? []) {
    output.push({ id: child.id, kind: kinds.get(child.id)!, x: round(child.x), y: round(child.y), width: round(child.width), height: round(child.height) })
    collect(child, kinds, output)
  }
}

function addGroups(document: SemanticDocument, output: LayoutItem[], geometry: Map<string, LayoutItem>): void {
  for (const item of document.items) {
    if (item.kind !== 'group') continue
    const members = item.members.map(id => geometry.get(id)!)
    const minX = Math.min(...members.map(member => member.x)) - 16
    const minY = Math.min(...members.map(member => member.y)) - 40
    const maxX = Math.max(...members.map(member => member.x + member.width)) + 16
    const maxY = Math.max(...members.map(member => member.y + member.height)) + 16
    const group = { id: item.id, kind: item.kind, x: minX, y: minY, width: Math.max(maxX - minX, textSize(item.label).width), height: maxY - minY }
    output.push(group); geometry.set(item.id, group)
  }
}

function connectionGeometry(item: Extract<SemanticItem, { kind: 'connection' }>, edge: ElkEdge | undefined, geometry: Map<string, LayoutItem>): LayoutItem {
  const section = edge?.sections?.[0]
  const points = section ? [section.startPoint, ...(section.bendPoints ?? []), section.endPoint].map(point => [round(point.x), round(point.y)] as [number, number]) : fallback(geometry.get(item.from)!, geometry.get(item.to)!)
  const xs = points.map(point => point[0]); const ys = points.map(point => point[1])
  const minX = Math.min(...xs); const minY = Math.min(...ys)
  const maxX = Math.max(...xs); const maxY = Math.max(...ys)
  const label = item.label ? textSize(item.label) : null
  return { id: item.id, kind: item.kind, x: minX, y: label ? minY - label.height : minY, width: Math.max(1, maxX - minX, label?.width ?? 0), height: Math.max(1, maxY - minY + (label?.height ?? 0)), points }
}

function addConnections(document: SemanticDocument, result: ElkNode, output: LayoutItem[], geometry: Map<string, LayoutItem>): void {
  const edges = new Map((result.edges ?? []).map(edge => [edge.id, edge]))
  for (const item of document.items) {
    if (item.kind !== 'connection') continue
    output.push(connectionGeometry(item, edges.get(item.id), geometry))
  }
}

function bounds(output: LayoutItem[]): LocalLayout['bounds'] {
  const visible = output.filter(item => item.kind !== 'container' || item.width > 0)
  return {
    min_x: Math.min(...visible.map(item => item.x)),
    min_y: Math.min(...visible.map(item => item.y)),
    max_x: Math.max(...visible.map(item => item.x + item.width)),
    max_y: Math.max(...visible.map(item => item.y + item.height)),
  }
}

export async function layoutBoard(document: SemanticDocument): Promise<LocalLayout> {
  if (document.items.length === 0) return { items: [], bounds: null }
  const result = await elk.layout(graph(document) as never) as unknown as ElkNode
  const kinds = new Map(document.items.map(item => [item.id, item.kind]))
  const output: LayoutItem[] = []
  collect(result, kinds, output)
  const geometry = new Map(output.map(item => [item.id, item]))
  addGroups(document, output, geometry)
  addConnections(document, result, output, geometry)
  const order = new Map(document.items.map((item, index) => [item.id, index]))
  output.sort((a, b) => order.get(a.id)! - order.get(b.id)!)
  return { items: output, bounds: bounds(output) }
}

function fallback(from: LayoutItem, to: LayoutItem): [number, number][] {
  return [[from.x + from.width, from.y + Math.round(from.height / 2)], [to.x, to.y + Math.round(to.height / 2)]]
}
