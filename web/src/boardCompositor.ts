import { pinnedAdvances } from './boardFont'
import { BOARD_FONT_FAMILY } from './boardFontFamily'

type Point = [number, number]
export type Rect = { x: number; y: number; width: number; height: number }
export type Pattern = 'flow' | 'stack' | 'cluster' | 'compare' | 'lanes'
type Role = 'heading' | 'primary' | 'note' | 'decision' | 'risk' | 'muted'
const roleFill = (role: string) => role === 'note' || role === 'decision' ? '#eef5fc' : role === 'risk' ? '#fff2d8' : 'transparent'

type Shape = 'rectangle' | 'ellipse' | 'diamond'
type Card = { id: string; kind: 'node' | 'note' | 'heading' | 'text'; text: string; role?: Role; shape?: Shape; parent?: string; lane?: number }
type Container = { id: string; kind: 'container'; text: string; pattern?: Pattern; parent?: string; horizontal?: boolean }
type Connection = { id: string; kind: 'connection'; from: string; to: string; label?: string }
export type Item = Card | Container | Connection | { id: string; kind: 'group'; members: string[] }
type NewCluster = {
  id: string; pattern: Pattern; items: Item[]; horizontal?: boolean; seed?: number
  placement?: { side: 'near' | 'inside' | 'after' | 'below' | 'right' | 'left' | 'above'; anchors: string[] }
}
type Edit =
  | { op: 'edit_text'; id: string; text: string }
  | { op: 'restyle'; id: string; role: Role }
  | { op: 'tidy' | 'move_relative'; ids: string[]; pattern?: Pattern; placement?: NewCluster['placement'] }
type Editable = Rect & {
  id: string; type: string; angle: number; strokeColor: string; backgroundColor: string;
  text?: string; originalText?: string; fontFamily?: number; fontSize?: number; lineHeight?: number;
  textAlign?: string; verticalAlign?: string; containerId?: string | null; frameId?: string | null;
  groupIds: string[]; points?: Point[]; startBinding?: { elementId: string } | null; endBinding?: { elementId: string } | null;
  customData?: { board: { layoutGroupId?: string; role?: string; part?: string; semanticId?: string; pattern?: Pattern } };
}
export type ComposeRequest = NewCluster | { edit: Edit; existing: Editable[] } | { validate: string[]; existing: Editable[] }
type Neighbor = Rect & { id: string; type?: string; strokeColor?: string; backgroundColor?: string; roughness?: number; fontSize?: number; fontFamily?: number; fillStyle?: string }
export type ComposeContext = { neighbors: Neighbor[]; previous?: Point; origin?: Point; viewport?: Rect }
type Element = Rect & { id: string; type: string; boundElements: { id: string; type: 'text' | 'arrow' }[]; frameId: string | null; groupIds: string[]; customData: { board: { semanticId: string; part: string; role: string; layoutGroupId: string } } } & Record<string, unknown>
type Metric = { metric: string; ids: string[]; actual: number; minimum?: number; maximum?: number }
export class LayoutQualityError extends Error {
  constructor(readonly metrics: Metric[], readonly fix: string) { super('candidate did not meet the board visual-quality gate') }
}

const GAP = 48
const MARGIN = 24
const right = (a: Rect) => a.x + a.width
const bottom = (a: Rect) => a.y + a.height
const center = (a: Rect): Point => [a.x + a.width / 2, a.y + a.height / 2]
const shift = <T extends Rect>(a: T, x: number, y: number): T => ({ ...a, x: a.x + x, y: a.y + y })
const expand = (a: Rect, d: number): Rect => ({ x: a.x - d, y: a.y - d, width: a.width + 2 * d, height: a.height + 2 * d })
const overlap = (a: Rect, b: Rect) => Math.max(0, Math.min(right(a), right(b)) - Math.max(a.x, b.x)) * Math.max(0, Math.min(bottom(a), bottom(b)) - Math.max(a.y, b.y))
const distance = (a: Point, b: Point) => Math.hypot(a[0] - b[0], a[1] - b[1])
const gap = (a: Rect, b: Rect) => Math.hypot(Math.max(0, a.x - right(b), b.x - right(a)), Math.max(0, a.y - bottom(b), b.y - bottom(a)))
export function enclosing(items: Rect[]): Rect {
  const x = Math.min(...items.map(a => a.x)), y = Math.min(...items.map(a => a.y))
  return { x, y, width: Math.max(...items.map(right)) - x, height: Math.max(...items.map(bottom)) - y }
}
const within = (a: Rect, b: Rect) => a.x >= b.x && a.y >= b.y && right(a) <= right(b) && bottom(a) <= bottom(b)
const pairs = <T>(list: T[]) => list.flatMap((a, i) => list.slice(i + 1).map(b => [a, b] as const))
const grid = (n: number) => Math.ceil(n / 16) * 16
const snap = (n: number) => Math.round(n / 16) * 16

function profile(neighbors: Neighbor[], anchor: Point) {
  const shapes = neighbors.filter(n => ['rectangle', 'ellipse', 'diamond'].includes(n.type ?? ''))
    .sort((a, b) => distance(center(a), anchor) - distance(center(b), anchor))
  const local = shapes.filter(n => distance(center(n), center(shapes[0])) <= 360).slice(0, 6)
  const nearest = local[0]
  const matching = local.filter(n => n.strokeColor === nearest.strokeColor && n.roughness === nearest.roughness && n.backgroundColor === nearest.backgroundColor && n.fillStyle === nearest.fillStyle)
  const coherent = matching.length >= 2 && matching.length > local.length / 2
  const measured = pairs(matching).map(([a, b]) => gap(a, b)).filter(n => n >= 32 && n <= 64).sort((a, b) => a - b)
  const font = coherent ? neighbors.filter(n => n.type === 'text' && n.fontFamily === 5 && n.fontSize && distance(center(n), center(nearest)) <= 360)
    .sort((a, b) => distance(center(a), center(nearest)) - distance(center(b), center(nearest)))[0] : undefined
  return {
    strokeColor: coherent ? nearest.strokeColor ?? '#1f2023' : '#1f2023',
    fill: coherent ? nearest.backgroundColor ?? 'transparent' : undefined,
    fillStyle: coherent ? nearest.fillStyle ?? 'solid' : 'solid',
    roughness: coherent && matching.every(n => n.roughness === 0) ? 0 : 1,
    fontSize: Math.min(24, Math.max(16, Math.round(font?.fontSize ?? 20))),
    gap: coherent && measured.length ? snap(measured[Math.floor(measured.length / 2)]) : GAP,
  }
}

function wrap(raw: string, limit: number, width: (s: string) => number) {
  return raw.replaceAll('\r\n', '\n').split('\n').flatMap(line => {
    const lines = ['']
    for (const word of line.trim().split(/[^\S\n\u00a0]+/u)) {
      const last = lines.at(-1)!
      const next = last ? `${last} ${word}` : word
      if (last && width(next) > limit) lines.push(word)
      else lines[lines.length - 1] = next
    }
    return lines
  })
}

function edge(box: Rect, shape: string, toward: Point): Point {
  const [x, y] = center(box)
  const dx = (toward[0] - x) / (box.width / 2), dy = (toward[1] - y) / (box.height / 2)
  const scale = (shape === 'ellipse' ? Math.hypot(dx, dy) : shape === 'diamond' ? Math.abs(dx) + Math.abs(dy) : Math.max(Math.abs(dx), Math.abs(dy))) || 1
  return [Math.round(x + dx * box.width / 2 / scale), Math.round(y + dy * box.height / 2 / scale)]
}

function hits(a: Point, b: Point, rect: Rect) {
  let enter = 0, leave = 1
  for (const [i, min, max] of [[0, rect.x, right(rect)], [1, rect.y, bottom(rect)]]) {
    const d = b[i] - a[i]
    if (!d) { if (a[i] < min || a[i] > max) return false; continue }
    const first = (min - a[i]) / d, last = (max - a[i]) / d
    enter = Math.max(enter, Math.min(first, last)); leave = Math.min(leave, Math.max(first, last))
  }
  return enter <= leave
}
const segments = (route: Point[]) => route.slice(1).map((p, i) => [route[i], p] as const)
function crosses([a, b]: readonly Point[], [c, d]: readonly Point[]) {
  const side = (p: Point, q: Point, r: Point) => (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
  return side(a, b, c) * side(a, b, d) < 0 && side(c, d, a) * side(c, d, b) < 0
}

// The intended visual offset is also the hard ceiling, not extra tolerance.
export const CONNECTION_LABEL_MAX_DISTANCE_PX = 8
const LABEL_ENDPOINT_CLEARANCE = 4
const LABEL_WIDTH = 144
const LABEL_LINES = 2
const PEER_GAP_MAX = 64

type MeasuredText = { width: number; height: number; lines: string[]; raw: string; size: number }

function shaftDistance(box: Rect, [a, b]: readonly Point[]) {
  if (hits(a, b, box)) return 0
  const dx = b[0] - a[0], dy = b[1] - a[1]
  const distances = [a, b].map(([x, y]) => gap(box, { x, y, width: 0, height: 0 }))
  for (const x of [box.x, right(box)]) for (const y of [box.y, bottom(box)]) {
    const t = Math.max(0, Math.min(1, ((x - a[0]) * dx + (y - a[1]) * dy) / (dx * dx + dy * dy || 1)))
    distances.push(Math.hypot(x - a[0] - t * dx, y - a[1] - t * dy))
  }
  return Math.min(...distances)
}

function arrowhead(route: Point[]) {
  const tip = route.at(-1)!, tail = route.at(-2)!
  const length = distance(tail, tip)
  if (!length) return []
  // Excalidraw's open arrowhead: 25 px or half the last segment, at 20 degrees.
  const angle = Math.PI / 9, scale = Math.min(25, length / 2) / length
  const dx = (tail[0] - tip[0]) * scale, dy = (tail[1] - tip[1]) * scale
  return [-angle, angle].map(a => [tip, [tip[0] + dx * Math.cos(a) - dy * Math.sin(a), tip[1] + dx * Math.sin(a) + dy * Math.cos(a)] as Point] as const)
}

type RoutedConnection = { item: Connection; arrow: Element; endpoints: Element[]; points: Point[] }

function attachConnectionLabel(link: RoutedConnection, size: number, advance: (s: string, size: number) => number, elements: Element[], routes: Point[][]) {
  const raw = link.item.label!
  const widthOf = (line: string) => advance(line, size)
  const frame = elements.find(e => e.id === link.arrow.frameId)
  const obstacles = elements.filter(e => e.type !== 'frame' && e.type !== 'arrow' && !e.containerId)
    .map(e => expand(e, link.endpoints.includes(e) ? LABEL_ENDPOINT_CLEARANCE : MARGIN))
  const shafts = routes.flatMap(segments)
  const heads = routes.flatMap(arrowhead)
  const own = segments(link.points)
  const max = CONNECTION_LABEL_MAX_DISTANCE_PX
  const measured = new Set<string>()
  let actualWidth = 0, actualLines = 0
  for (let limit = LABEL_WIDTH; limit > 0; limit--) {
    const lines = wrap(raw, limit, widthOf)
    const key = lines.join('\n')
    if (measured.has(key)) continue
    measured.add(key)
    const width = Math.max(1, ...lines.map(widthOf)), height = Math.ceil(lines.length * size * 1.25)
    if (limit === LABEL_WIDTH) { actualWidth = width; actualLines = lines.length }
    if (width > LABEL_WIDTH || lines.length > LABEL_LINES) break
    const label: MeasuredText = { width, height, lines, raw, size }
    for (const [a, b] of own) {
      const length = distance(a, b)
      if (!length) continue
      let nx = (b[1] - a[1]) / length, ny = (a[0] - b[0]) / length
      if (nx < 0 || nx === 0 && ny > 0) { nx = -nx; ny = -ny }
      const radius = (Math.abs(nx) * width + Math.abs(ny) * height) / 2
      for (let slide = 0; slide <= Math.ceil(length / 2); slide++) for (const direction of slide ? [1, -1] : [1]) {
        const t = Math.max(0, Math.min(1, 0.5 + direction * slide / length))
        for (const side of [1, -1]) for (let offset = max; offset > LABEL_ENDPOINT_CLEARANCE; offset--) {
          const spot = {
            x: a[0] + t * (b[0] - a[0]) + side * nx * (radius + offset) - width / 2,
            y: a[1] + t * (b[1] - a[1]) + side * ny * (radius + offset) - height / 2,
            width, height,
          }
          // Match the compositor's integer text origins without rounding away the distance check.
          spot.x = Math.round(spot.x); spot.y = Math.round(spot.y)
          if (frame && !within(spot, frame) || obstacles.some(e => overlap(spot, e))) continue
          if (shafts.some(([p, q]) => hits(p, q, expand(spot, LABEL_ENDPOINT_CLEARANCE))) || heads.some(([p, q]) => hits(p, q, spot))) continue
          if (Math.min(...own.map(segment => shaftDistance(spot, segment))) <= max) return { label, spot }
        }
      }
    }
  }
  const ids = [link.item.id]
  const metrics: Metric[] = []
  if (actualWidth > LABEL_WIDTH) metrics.push({ metric: 'line_width_px', ids, actual: actualWidth, maximum: LABEL_WIDTH })
  if (actualLines > LABEL_LINES) metrics.push({ metric: 'label_lines', ids, actual: actualLines, maximum: LABEL_LINES })
  return { metrics: metrics.length ? metrics : [{ metric: 'connection_label_slots', ids, actual: 0, minimum: 1 }] }
}

function fallbackConnectionLabel(link: RoutedConnection, advance: Awaited<ReturnType<typeof pinnedAdvances>>) {
  const size = 16, raw = link.item.label!
  const widthOf = (line: string) => advance(line, size)
  const lines = wrap(raw, LABEL_WIDTH, widthOf)
  const width = Math.max(1, ...lines.map(widthOf)), height = Math.ceil(lines.length * size * 1.25)
  const [a, b] = segments(link.points).sort(([a, b], [c, d]) => distance(c, d) - distance(a, b))[0]
  const [x, y] = [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2]
  return { label: { width, height, lines, raw, size }, spot: { x: Math.round(x - width / 2), y: Math.round(y - height / 2) } }
}

/** Compiles one semantic layout group. Context is read-only; a rejected candidate has no effects. */
export function composeCluster(request: NewCluster, context: ComposeContext): Promise<{ elements: Element[]; bounds: Rect | null }>
export function composeCluster(request: ComposeRequest, context: ComposeContext): Promise<{ elements: Editable[]; bounds: Rect | null; geometryChanged?: boolean }>
export async function composeCluster(request: ComposeRequest, context: ComposeContext): Promise<{ elements: (Element | Editable)[]; bounds: Rect | null; geometryChanged?: boolean }> {
  if ('validate' in request) return validateExisting(request.existing, request.validate)
  const advance = await pinnedAdvances()
  if ('edit' in request) return editExisting(request.edit, request.existing, context, advance)
  const result = compose(request, context, advance, 0, 0)
  const failure = compositionFailure(result)
  if (failure) throw failure
  if (!result.slotFailure) return result.scene
  // Reflow only agent candidates; stored content is materialized once.
  if (result.slotFailure.every(metric => metric.metric === 'connection_label_slots')) {
    for (const [rows, columns] of [[GAP, 0], [0, GAP], [GAP, GAP], [PEER_GAP_MAX, 0], [0, PEER_GAP_MAX], [PEER_GAP_MAX, GAP], [GAP, PEER_GAP_MAX], [PEER_GAP_MAX, PEER_GAP_MAX]]) {
      if (Math.max(rows, columns) <= result.baseGap) continue
      const wider = compose(request, context, advance, rows, columns)
      if (!wider.slotFailure && !compositionFailure(wider)) return wider.scene
    }
  }
  throw new LayoutQualityError(result.slotFailure, 'shorten the connection label or split the layout into groups with clearer routes')
}

function compositionFailure({ labelMetrics, routeMetrics, slotFailure, intrinsicMetrics, placementMetrics }: ReturnType<typeof compose>) {
  if (labelMetrics.length) return new LayoutQualityError(labelMetrics, 'split the label or move the content into a body text block')
  if (routeMetrics.length) return new LayoutQualityError(routeMetrics, 'choose a pattern with clearer routes')
  if (slotFailure) return
  if (intrinsicMetrics.length) return new LayoutQualityError(intrinsicMetrics, 'choose stack or split the items into smaller layout groups')
  if (placementMetrics.length) return new LayoutQualityError(placementMetrics, 'choose a different anchor or narrow the selected set')
}

export async function materializeCluster(request: NewCluster, context: ComposeContext) {
  return compose(request, context, await pinnedAdvances(), 0, 0).scene
}

function compose(request: NewCluster, context: ComposeContext, advance: Awaited<ReturnType<typeof pinnedAdvances>>, rowMinimum: number, columnMinimum: number) {
  const { items, placement } = request
  const ids = new Set(items.map(i => i.id))
  if (ids.size !== items.length) throw new Error('duplicate semantic ID')
  const neighbors = context.neighbors
  const anchors = placement ? placement.anchors.map(id => {
    const neighbor = neighbors.find(n => n.id === id)
    if (!neighbor) throw new Error(`unknown anchor ${id}`)
    return neighbor
  }) : neighbors.slice(-1)
  const focus = anchors.length ? enclosing(anchors) : null
  const anchor = context.origin ?? (focus ? center(focus) : context.previous ?? [0, 0])
  const style = profile(neighbors, anchor)
  const seed = request.seed ?? 1
  const { pattern } = request
  const connections = items.filter((item): item is Connection => item.kind === 'connection')
  const elements: Element[] = []
  const metrics: Metric[] = []
  const record = (metric: string, ids: string[], actual: number, minimum?: number, maximum?: number) => {
    if ((minimum !== undefined && actual < minimum) || (maximum !== undefined && actual > maximum)) metrics.push({ metric, ids, actual, minimum, maximum })
  }
  const index = new Map<string, Element>()
  function element(id: string, part: string, role: string, type: string, rect: Rect, fill = 'transparent'): Element {
    const value: Element = {
      ...rect, id: `${id}:${part}`, type, angle: 0, strokeColor: style.strokeColor, backgroundColor: fill,
      fillStyle: style.fillStyle, strokeWidth: 2, strokeStyle: 'solid', roughness: style.roughness, opacity: 100,
      seed, groupIds: [], frameId: null, roundness: null, boundElements: [], locked: false,
      customData: { board: { semanticId: id, part, role, layoutGroupId: request.id } },
    }
    elements.push(value)
    if (part !== 'node-label' && part !== 'title' && part !== 'connection-label') index.set(id, value)
    return value
  }
  function measure(id: string, raw: string, size: number, limit: number, maxLines?: number) {
    const widthOf = (label: string) => advance(label, size)
    const lines = wrap(raw, limit, widthOf)
    const width = Math.max(1, ...lines.map(widthOf)), height = Math.ceil(lines.length * size * 1.25)
    record('line_width_px', [id], width, undefined, limit)
    if (maxLines) record('label_lines', [id], lines.length, 1, maxLines)
    return { width, height, lines, raw, size }
  }
  function text(item: Item, part: string, role: string, measured: ReturnType<typeof measure>, x: number, y: number, owner?: Element, centered = false) {
    const { width, height, size, lines, raw } = measured
    const label = element(item.id, part, role, 'text', { x, y, width, height })
    Object.assign(label, { fontFamily: BOARD_FONT_FAMILY, fontSize: size, text: lines.join('\n'), originalText: raw, lineHeight: 1.25, autoResize: false, textAlign: centered ? 'center' : 'left', verticalAlign: centered ? 'middle' : 'top', containerId: owner?.id ?? null })
    if (owner) owner.boundElements.push({ id: label.id, type: 'text' })
    return label
  }
  type Block = { id: string; width: number; height: number; card?: boolean; lines?: number; role?: string; lane?: number; draw: (x: number, y: number, w: number, h: number) => void }
  const parents = new Map<string, (Card | Container)[]>()
  for (const item of items) if ('text' in item) {
    const children = parents.get(item.parent ?? '') ?? []
    children.push(item); parents.set(item.parent ?? '', children)
  }
  function block(item: Card | Container, ancestors: Set<string>): Block {
    if (item.kind === 'container') {
      if (ancestors.has(item.id)) throw new Error('recursive layout container')
      const title = measure(item.id, item.text, style.fontSize + 4, 248, 3)
      const content = arrange(parents.get(item.id) ?? [], item.pattern ?? 'stack', new Set([...ancestors, item.id]), item.horizontal)
      const top = grid(title.height + 36)
      return { id: item.id, width: Math.max(title.width + 32, content.width + 32, 160), height: Math.max(96, top + content.height + 48), draw(x, y, width, height) {
        const frame = element(item.id, 'container', 'heading', 'frame', { x, y, width, height })
        Object.assign(frame, { name: null, strokeColor: '#bbb', roughness: 0, fillStyle: 'solid' })
        text(item, 'title', 'heading', title, x + 16, y + 12).frameId = frame.id
        const start = elements.length
        content.draw(x + 16, y + top)
        for (const child of elements.slice(start)) child.frameId ??= frame.id
      } }
    }
    const role = item.role ?? (item.kind === 'node' ? 'primary' : item.kind === 'text' ? 'muted' : item.kind)
    const card = item.kind === 'node' || item.kind === 'note'
    const centered = item.kind === 'node' && role !== 'note'
    const shape = item.shape ?? (role === 'decision' ? 'diamond' : 'rectangle')
    const padFactor = shape === 'ellipse' ? Math.SQRT1_2 : shape === 'diamond' ? 0.5 : 1
    const measured = measure(item.id, item.text, style.fontSize + (role === 'heading' ? 4 : 0), card ? Math.min(204, Math.floor(280 * padFactor) - 32) : 248, card ? 3 : undefined)
    const width = card ? Math.max(160, grid((measured.width + 32) / padFactor)) : measured.width
    const height = card ? Math.max(80, grid((measured.height + 24) / padFactor), grid(width / 4)) : measured.height
    if (card) record('card_height_px', [item.id], height, 56, 144)
    return { id: item.id, width, height, card, role, lines: measured.lines.length, lane: item.lane, draw(x, y, w, h) {
      if (!card) { text(item, item.kind, role, measured, x, y); return }
      const fill = style.fill ?? roleFill(role)
      const owner = element(item.id, 'node', role, shape, { x, y, width: w, height: h }, fill)
      const px = centered ? Math.floor((w - measured.width) / 2) : Math.ceil(w * (1 - padFactor) / 2) + 16, py = Math.floor((h - measured.height) / 2)
      text(item, 'node-label', role, measured, x + px, y + py, owner, centered)
      record('text_horizontal_padding_px', [item.id], Math.min(px, w - px - measured.width) - w * (1 - padFactor) / 2, 12)
      record('text_vertical_padding_px', [item.id], Math.min(py, h - py - measured.height) - h * (1 - padFactor) / 2, 10)
      record('node_aspect', [item.id], w / h, 1, 4)
      if (h === 72) record('strip_width_px', [item.id], w, undefined, 288)
    } }
  }
  function arrange(children: (Card | Container)[], mode: Pattern, ancestors: Set<string>, horizontal = false) {
    const blocks = children.map(item => block(item, ancestors))
    const cards = blocks.filter(b => b.card)
    // Peers share one width; a wrapped label may need a taller card.
    const width = Math.max(0, ...cards.map(b => b.width))
    for (const card of cards) {
      card.width = width
      card.height = Math.max(...cards.filter(b => b.role === card.role && b.lines === card.lines).map(b => b.height))
    }
    const body = blocks.filter(b => b.role !== 'heading' || b.card)
    const headings = blocks.filter(b => !body.includes(b))
    const columns = mode === 'compare' || mode === 'lanes' || mode === 'cluster' && body.length > 2 || mode === 'flow' && (horizontal || body.length > 2)
    const count = !columns ? 1 : mode === 'compare' || mode === 'lanes' ? 2 : Math.min(3, Math.ceil(Math.sqrt(body.length)))
    const rows: Block[][] = headings.map(h => [h])
    if (mode === 'compare' || mode === 'lanes') {
      const left = body.filter((b, i) => (b.lane ?? i % 2) === 0)
      const right = body.filter(b => !left.includes(b))
      for (let i = 0; i < Math.max(left.length, right.length); i++) rows.push([left[i], right[i]])
    } else for (let i = 0; i < body.length; i += Math.max(1, count)) rows.push(body.slice(i, i + count))
    const widths = Array.from({ length: Math.max(1, count) }, (_, c) => Math.max(0, ...rows.filter(r => !headings.includes(r[0])).map(r => r[c]?.width ?? 0)))
    const heights = rows.map(row => Math.max(...row.filter(Boolean).map(b => b.height)))
    const rowGap = Math.max(rowMinimum, mode === 'lanes' ? PEER_GAP_MAX : style.gap)
    const breakGap = Math.max(columnMinimum, mode === 'lanes' || mode === 'flow' && horizontal ? PEER_GAP_MAX : style.gap)
    const w = Math.max(0, ...headings.map(b => b.width), widths.reduce((a, b) => a + b, 0) + Math.max(0, widths.filter(Boolean).length - 1) * breakGap)
    return { width: w, height: heights.reduce((a, b) => a + b, 0) + Math.max(0, rows.length - 1) * rowGap, draw(x: number, y: number) {
      rows.forEach((row, r) => {
        let left = x
        row.forEach((b, c) => { if (b) b.draw(left, y, b.width, b.height); left += widths[c] + breakGap })
        for (const [a, b] of pairs(row.filter(v => v?.card))) {
          const first = index.get(a.id)!, second = index.get(b.id)!
          record('peer_row_alignment_px', [a.id, b.id], Math.abs(first.y - second.y), undefined, 2)
          record('peer_gap_px', [a.id, b.id], second.x - right(first), 32, row.indexOf(b) - row.indexOf(a) === 1 ? PEER_GAP_MAX : undefined)
        }
        if (r && !headings.includes(row[0]) && !headings.includes(rows[r - 1][0])) row.forEach((b, c) => {
          const a = rows[r - 1][c]
          if (!a?.card || !b?.card) return
          const first = index.get(a.id)!, second = index.get(b.id)!
          record('peer_column_alignment_px', [a.id, b.id], Math.abs(first.x - second.x), undefined, 2)
          record('peer_gap_px', [a.id, b.id], second.y - bottom(first), 32, PEER_GAP_MAX)
        })
        y += heights[r] + rowGap
      })
    } }
  }
  const root = arrange(parents.get('') ?? [], pattern, new Set(), request.horizontal)
  root.draw(0, 0)
  const labelMetrics = metrics.splice(0)
  for (const item of items) if ('text' in item && !index.has(item.id)) throw new Error(`unresolved container for ${item.id}`)
  if (!elements.length) return { scene: { elements, bounds: null }, baseGap: style.gap, labelMetrics, routeMetrics: [], intrinsicMetrics: [], placementMetrics: [] }

  const routes: Point[][] = []
  const links: RoutedConnection[] = []
  for (const item of connections) {
    const a = index.get(item.from), b = index.get(item.to)
    if (!a || !b || a === b) throw new Error(`invalid endpoints for ${item.id}`)
    const blocks = elements.filter(e => e !== a && e !== b && e.type !== 'frame' && e.type !== 'arrow' && e.containerId !== a.id && e.containerId !== b.id)
    const route = bestRoute(a, b, blocks, routes)
    record('connection_obstacles', [item.id, ...route.collisions.map(e => e.id)], route.collisions.length, undefined, 0)
    record('connection_crossings', [item.id], route.crossings, undefined, 0)
    routes.push(route.points)
    const [x, y] = route.points[0]
    const rect = enclosing(route.points.map(([x, y]) => ({ x, y, width: 0, height: 0 })))
    const arrow = element(item.id, 'connection', 'connection', 'arrow', { x, y, width: rect.width, height: rect.height })
    arrow.frameId = a.frameId === b.frameId ? a.frameId : null
    const binding = (target: Element) => ({ elementId: target.id, focus: 0, gap: 1, fixedPoint: null })
    Object.assign(arrow, { points: route.points.map(([px, py]) => [px - x, py - y]), startBinding: binding(a), endBinding: binding(b), startArrowhead: null, endArrowhead: 'arrow', lastCommittedPoint: null, elbowed: false })
    for (const node of [a, b]) node.boundElements.push({ id: arrow.id, type: 'arrow' })
    links.push({ item, arrow, endpoints: [a, b], points: route.points })
  }
  const routeMetrics = metrics.splice(0)
  // The shaft corridor needs less whitespace than unrelated elements; only its own endpoints share it.
  const labelEndpoints = new Map<Element, Element[]>()
  let slotFailure: Metric[] | undefined
  for (const link of links) if (link.item.label) {
    const attachment = attachConnectionLabel(link, pattern === 'lanes' ? 12 : 16, advance, elements, routes)
    if (attachment.metrics) slotFailure ??= attachment.metrics
    const { spot, label } = attachment.spot ? attachment : fallbackConnectionLabel(link, advance)
    const placed = text(link.item, 'connection-label', 'muted', label, spot.x, spot.y)
    placed.frameId = link.arrow.frameId
    labelEndpoints.set(placed, link.endpoints)
  }
  for (const item of items) if (item.kind === 'group') {
    if (!item.members.length || item.members.some(id => !index.has(id))) throw new Error(`invalid group ${item.id}`)
    for (const e of elements) if (item.members.includes(e.customData.board.semanticId)) e.groupIds.push(`${request.id}:${item.id}`)
  }
  const visible = elements.filter(e => e.type !== 'frame' && e.type !== 'arrow' && !e.containerId)
  for (const [a, b] of pairs(visible)) {
    const endpoint = labelEndpoints.get(a)?.includes(b) || labelEndpoints.get(b)?.includes(a)
    const padding = endpoint ? LABEL_ENDPOINT_CLEARANCE / 2 : MARGIN / 2
    record('expanded_overlap_px2', [a.id, b.id], overlap(expand(a, padding), expand(b, padding)), undefined, 0)
  }
  for (const e of elements) if (e.frameId) record('outside_frame', [e.id, e.frameId], Number(!within(e.type === 'arrow' ? enclosing((e.points as Point[]).map(([x, y]) => ({ x: x + e.x, y: y + e.y, width: 0, height: 0 }))) : e, elements.find(frame => frame.id === e.frameId)!)), undefined, 0)
  const local = enclosing([...elements.filter(e => e.type !== 'arrow'), ...routes.flat().map(([x, y]) => ({ x, y, width: 0, height: 0 }))])
  // The layout envelope includes its intentional white-space margin; no invisible elements are emitted.
  const envelope = expand(local, MARGIN)
  // A single unboxed text block has typography, not cluster proportions.
  if (elements.length !== 1 || elements[0].type !== 'text') {
    record('cluster_aspect', [request.id], envelope.width / envelope.height, 0.6, pattern === 'lanes' || pattern === 'flow' && request.horizontal ? 3 : 2)
    if (visible.length) record('cluster_density', [request.id], visible.reduce((sum, e) => sum + e.width * e.height, 0) / (envelope.width * envelope.height), 0.28, 0.68)
  }
  const intrinsicMetrics = metrics.splice(0)

  if (context.origin) {
    const [x, y] = context.origin
    return { scene: positioned(elements, local, x, y), slotFailure, baseGap: style.gap, labelMetrics, routeMetrics, intrinsicMetrics, placementMetrics: metrics }
  }
  const best = bestPlacement(local, context, placement, anchors)
  record('inside_overflow', [request.id], best.overflow, undefined, 0)
  for (const n of best.close) record('cluster_gap_px', [request.id, n.id], gap(n, best.bounds), 48)
  return { scene: positioned(elements, local, best.bounds.x, best.bounds.y), slotFailure, baseGap: style.gap, labelMetrics, routeMetrics, intrinsicMetrics, placementMetrics: metrics }
}

function positioned(elements: Element[], local: Rect, x: number, y: number) {
  return { elements: elements.map(e => shift(e, x - local.x, y - local.y)).sort((a, b) => Number(b.type === 'arrow') - Number(a.type === 'arrow')), bounds: { ...local, x, y } }
}

function bestPlacement(local: Rect, context: ComposeContext, placement: NewCluster['placement'], anchors: Neighbor[]) {
  const focus = anchors.length ? enclosing(anchors) : null
  const anchor = focus ? center(focus) : context.previous ?? [0, 0]
  const inside = placement?.side === 'inside'
  const obstacles = context.neighbors.filter(e => !inside || !anchors.includes(e))
  const side = placement?.side === 'after' ? 'right' : placement?.side
  const sides = [...new Set([side, 'below', 'right', 'left', 'above'])]
  const translations: Point[] = []
  if (focus) {
    const [cx, cy] = center(focus)
    if (inside) translations.push([snap(cx - local.width / 2), snap(cy - local.height / 2)])
    else for (const direction of sides) {
      const vertical = direction === 'below' || direction === 'above'
      if (!vertical && direction !== 'right' && direction !== 'left') continue
      for (const clearance of [48, 64, 80, 96]) for (const offset of [0, -32, 32, -64, 64, -128, 128]) {
        translations.push(vertical
          ? [snap(cx - local.width / 2) + offset, direction === 'below' ? grid(bottom(focus) + clearance) : -grid(local.height + clearance - focus.y)]
          : [direction === 'right' ? grid(right(focus) + clearance) : -grid(local.width + clearance - focus.x), snap(cy - local.height / 2) + offset])
      }
    }
  } else translations.push(context.previous ?? [0, 0])
  const candidates = translations.map(([x, y], order) => {
    const bounds = { ...local, x, y }
    const close = obstacles.filter(n => gap(n, bounds) < GAP)
    const overflow = inside && focus && !within(expand(bounds, 12), focus) ? 1 : 0
    const score = distance(center(bounds), anchor) + (context.previous ? distance([x, y], context.previous) * 0.2 : 0)
      + (context.viewport && !within(bounds, context.viewport) ? 96 : 0) + order * 4 + (side && side !== 'near' && order >= 28 ? 256 : 0)
    return { x: x - local.x, y: y - local.y, close, overflow, score, bounds }
  }).sort((a, b) => a.overflow - b.overflow || a.close.length - b.close.length || a.score - b.score)
  return candidates[0]
}

function bestRoute<T extends Rect & { type: string }>(a: T, b: T, blocks: T[], routes: Point[][]) {
  const [ax, ay] = center(a), [bx, by] = center(b)
  const bends: Point[][] = [[], [[ax, by]], [[bx, ay]]]
  for (const obstacle of blocks.filter(e => hits([ax, ay], [bx, by], expand(e, 8)))) {
    for (const x of [obstacle.x - 12, right(obstacle) + 12]) bends.push([[x, ay], [x, by]])
    for (const y of [obstacle.y - 12, bottom(obstacle) + 12]) bends.push([[ax, y], [bx, y]])
  }
  const options = bends.map(via => {
    const points = [edge(a, a.type, via[0] ?? [bx, by]), ...via, edge(b, b.type, via.at(-1) ?? [ax, ay])]
    const lines = segments(points)
    const collisions = blocks.filter(e => lines.some(([p, q]) => hits(p, q, expand(e, 4))))
    const crossings = routes.filter(route => segments(route).some(line => lines.some(other => crosses(line, other)))).length
    return { points, collisions, crossings, cost: lines.reduce((length, [p, q]) => length + distance(p, q), 0) + via.length * 16 }
  }).sort((a, b) => a.collisions.length - b.collisions.length || a.crossings - b.crossings || a.cost - b.cost)
  return options[0]
}

function editText(edit: Extract<Edit, { op: 'edit_text' }>, target: Editable, existing: Editable[], byId: Map<string, Editable>, changes: Map<string, Editable>, advance: Awaited<ReturnType<typeof pinnedAdvances>>) {
  const label = target.type === 'text' ? target : existing.find(element => element.containerId === target.id)!
  const owner = label.containerId ? byId.get(label.containerId) : undefined
  const size = label.fontSize!
  const width = (line: string) => advance(line, size)
  const before = label.text!.split('\n')
  const limit = owner ? Math.max(owner.width - 32, 248) : Math.max(label.width, 248)
  const lines = wrap(edit.text, limit, width)
  const geometryChanged = label.fontFamily !== BOARD_FONT_FAMILY || before.length !== lines.length ||
    before.some((line, i) => (i + 1 < lines.length && line.length !== lines[i].length) || width(line) !== width(lines[i] ?? ''))
  const next = { ...label, text: lines.join('\n'), originalText: edit.text, fontFamily: BOARD_FONT_FAMILY, lineHeight: 1.25 }
  if (geometryChanged) {
    next.width = Math.max(1, ...lines.map(width))
    next.height = Math.ceil(1.25 * size * lines.length)
    if (owner) {
      const resized = { ...owner, width: Math.max(owner.width, next.width + 32), height: Math.max(owner.height, next.height + 24) }
      next.x = resized.x + (resized.width - next.width) / 2
      next.y = resized.y + (resized.height - next.height) / 2
      if (resized.width !== owner.width || resized.height !== owner.height) changes.set(owner.id, resized)
    }
  }
  changes.set(label.id, next)
  return geometryChanged
}

function movesWith(element: Editable, target: Editable) {
  if (element.containerId === target.id || element.frameId === target.id || element.groupIds.some(id => target.groupIds.includes(id))) return true
  const layoutGroup = element.customData?.board.layoutGroupId
  return Boolean(layoutGroup && layoutGroup === target.customData?.board.layoutGroupId)
}

function selectionClosure(ids: string[], existing: Editable[], byId: Map<string, Editable>) {
  const selected = new Set(ids)
  // Moving a container, group or frame moves its contents as a unit.
  const pending = [...selected]
  while (pending.length) {
    const target = byId.get(pending.pop()!)!
    for (const element of existing) if (!selected.has(element.id) && movesWith(element, target)) {
      selected.add(element.id)
      pending.push(element.id)
    }
  }
  return selected
}

function placeSelection(ids: string[], selected: Set<string>, elements: Editable[], local: Rect, context: ComposeContext, placement: NonNullable<NewCluster['placement']>, changes: Map<string, Editable>) {
  const anchors = placement.anchors.map(id => context.neighbors.find(e => e.id === id)!)
  const next = bestPlacement(local, { ...context, neighbors: context.neighbors.filter(e => !selected.has(e.id)) }, placement, anchors)
  const metrics: Metric[] = next.close.map(n => ({ metric: 'cluster_gap_px', ids: [...ids, n.id], actual: gap(n, next.bounds), minimum: GAP }))
  if (next.overflow) metrics.push({ metric: 'inside_overflow', ids, actual: next.overflow, maximum: 0 })
  if (metrics.length) throw new LayoutQualityError(metrics, 'choose a different anchor or narrow the selected set')
  for (const element of elements) changes.set(element.id, shift(element, next.x, next.y))
}

function tidyUnit(root: Editable, elements: Editable[], changes: Map<string, Editable>) {
  const unit = [root]
  for (let i = 0; i < unit.length; i++) for (const element of elements) {
    if (!changes.has(element.id) && !unit.includes(element) && movesWith(element, unit[i])) unit.push(element)
  }
  return unit
}

function tidySelection(ids: string[], pattern: Pattern | undefined, selected: Set<string>, local: Rect, elements: Editable[], byId: Map<string, Editable>, changes: Map<string, Editable>) {
  // Reflow independent selected units; preserve the geometry inside each unit.
  let x = local.x, y = local.y, rowHeight = 0, count = 0
  const columns = pattern === 'stack' ? 1 : pattern === 'compare' || pattern === 'lanes' ? 2 : Math.min(3, Math.ceil(Math.sqrt(ids.length)))
  for (const id of [...ids, ...selected]) {
    if (changes.has(id)) continue
    const unit = tidyUnit(byId.get(id)!, elements, changes)
    const bounds = enclosing(unit)
    for (const element of unit) changes.set(element.id, shift(element, x - bounds.x, y - bounds.y))
    x += bounds.width + GAP; rowHeight = Math.max(rowHeight, bounds.height)
    if (++count % columns === 0) { x = local.x; y += rowHeight + GAP; rowHeight = 0 }
  }
}

function transformSelection(edit: Extract<Edit, { ids: string[] }>, existing: Editable[], byId: Map<string, Editable>, context: ComposeContext, changes: Map<string, Editable>) {
  const selected = selectionClosure(edit.ids, existing, byId)
  const elements = existing.filter(element => selected.has(element.id))
  const local = enclosing(elements)
  if (edit.op === 'move_relative' && edit.placement) {
    placeSelection(edit.ids, selected, elements, local, context, edit.placement, changes)
  } else {
    tidySelection(edit.ids, edit.pattern, selected, local, elements, byId, changes)
  }
}

function reroutedPoints(element: Editable, route: Editable, start: Editable | undefined, end: Editable | undefined, existing: Editable[], changes: Map<string, Editable>) {
  const points = route.points!.map(([x, y]): Point => [x + route.x, y + route.y])
  if (start && end && !start.angle && !end.angle && !element.angle) {
    const view = existing.map(e => changes.get(e.id) ?? e)
    const blocks = view.filter(e => ![start.id, end.id].includes(e.id) && !['frame', 'arrow', 'line'].includes(e.type) && e.containerId !== start.id && e.containerId !== end.id)
    const other = view.filter(e => e.id !== element.id && e.type === 'arrow' && e.points).map(e => e.points!.map(([x, y]): Point => [x + e.x, y + e.y]))
    return bestRoute(start, end, blocks, other).points
  }
  if (start) points[0] = edge(start, start.type, end ? center(end) : points.at(-1)!)
  if (end) points[points.length - 1] = edge(end, end.type, start ? center(start) : points[0])
  return points
}

function rerouteBindings(existing: Editable[], byId: Map<string, Editable>, changes: Map<string, Editable>) {
  for (const element of existing) {
    const startId = element.startBinding?.elementId, endId = element.endBinding?.elementId
    if (!element.points || ![startId, endId].some(id => {
      const old = id && byId.get(id), next = id && changes.get(id)
      return old && next && (old.x !== next.x || old.y !== next.y || old.width !== next.width || old.height !== next.height || old.angle !== next.angle)
    })) continue
    const route = changes.get(element.id) ?? element
    const start = startId ? changes.get(startId) ?? byId.get(startId) : undefined
    const end = endId ? changes.get(endId) ?? byId.get(endId) : undefined
    const points = reroutedPoints(element, route, start, end, existing, changes)
    const bounds = enclosing(points.map(([x, y]) => ({ x, y, width: 0, height: 0 })))
    const [x, y] = points[0]
    changes.set(element.id, { ...route, ...bounds, x, y, points: points.map(([px, py]) => [px - x, py - y]) })
  }
}

function editExisting(edit: Edit, existing: Editable[], context: ComposeContext, advance: Awaited<ReturnType<typeof pinnedAdvances>>) {
  const byId = new Map(existing.map(element => [element.id, element]))
  const changes = new Map<string, Editable>()
  let geometryChanged = false
  if (edit.op === 'restyle') {
    const target = byId.get(edit.id)!
    const fill = roleFill(edit.role)
    const board = target.customData?.board
    changes.set(target.id, { ...target, backgroundColor: target.type === 'text' ? 'transparent' : fill, customData: { board: { ...board, role: edit.role } } })
  } else if (edit.op === 'edit_text') {
    geometryChanged = editText(edit, byId.get(edit.id)!, existing, byId, changes, advance)
  } else {
    transformSelection(edit, existing, byId, context, changes)
    geometryChanged = true
  }
  rerouteBindings(existing, byId, changes)
  const elements = [...changes.values()]
  return { elements, bounds: elements.length ? expand(enclosing(elements), GAP) : null, geometryChanged }
}

function validateExisting(existing: Editable[], ids: string[]) {
  const candidate = new Set(ids)
  const items = existing.filter(element => candidate.has(element.id))
  const metrics: Metric[] = []
  const check = (metric: string, ids: string[], actual: number, minimum?: number, maximum?: number) => {
    if ((minimum !== undefined && actual < minimum) || (maximum !== undefined && actual > maximum)) metrics.push({ metric, ids, actual, minimum, maximum })
  }
  const visible = (element: Editable) => !['frame', 'arrow', 'line'].includes(element.type)
  const mark = (element: Editable) => visible(element) && !element.containerId
  const nodes = items.filter(e => ['rectangle', 'diamond', 'ellipse'].includes(e.type))
  for (const node of nodes) check('node_aspect', [node.id], node.width / Math.max(1, node.height), 1, 4)
  const byId = new Map(existing.map(e => [e.id, e]))
  const linked = (a: Editable, b: Editable) => a.containerId === b.id || b.containerId === a.id || a.frameId === b.id || b.frameId === a.id
  for (const a of items) {
    const owner = a.containerId && byId.get(a.containerId)
    if (a.type === 'text' && owner) {
      check('text_padding_x_px', [a.id, owner.id], Math.min(a.x - owner.x, right(owner) - right(a)), 12)
      check('text_padding_y_px', [a.id, owner.id], Math.min(a.y - owner.y, bottom(owner) - bottom(a)), 10)
      check('label_lines', [a.id], a.text!.split('\n').length, 1, 3)
    }
    const parent = a.frameId && byId.get(a.frameId)
    if (parent) check('outside_frame', [a.id, parent.id], Number(!within(a, parent)), undefined, 0)
    for (const b of existing) {
      if (a === b || candidate.has(b.id) && a.id > b.id || linked(a, b)) continue
      if (!visible(a) || !visible(b)) continue
      const isLabelOf = (label: Editable, peer: Editable) => {
        const data = label.customData?.board
        if (data?.part !== 'connection-label') return false
        const link = existing.find(e => e.type === 'arrow' && e.customData?.board.layoutGroupId === data.layoutGroupId && e.customData?.board.semanticId === data.semanticId)
        return link?.startBinding?.elementId === peer.id || link?.endBinding?.elementId === peer.id
      }
      const padding = isLabelOf(a, b) || isLabelOf(b, a) ? LABEL_ENDPOINT_CLEARANCE / 2 : MARGIN / 2
      check('expanded_overlap_px2', [a.id, b.id], overlap(expand(a, padding), expand(b, padding)), undefined, 0)
    }
  }
  const arrows = existing.filter(e => e.type === 'arrow' && e.points && e.points.length > 1)
  const route = (e: Editable) => segments(e.points!.map(([x, y]) => [e.x + x, e.y + y]))
  for (const arrow of arrows) {
    const endpoints = [arrow.startBinding?.elementId, arrow.endBinding?.elementId]
    const points = route(arrow)
    const targets = existing.filter(e => visible(e) && (candidate.has(arrow.id) || candidate.has(e.id)) && !endpoints.includes(e.id) && !(e.containerId && endpoints.includes(e.containerId)))
    const obstacles = targets.filter(e => points.some(([a, b]) => hits(a, b, e)))
    check('connection_obstacles', [arrow.id, ...obstacles.map(e => e.id)], obstacles.length, undefined, 0)
    for (const other of arrows) if (arrow.id < other.id && (candidate.has(arrow.id) || candidate.has(other.id))) {
      check('connection_crossings', [arrow.id, other.id], Number(points.some(a => route(other).some(b => crosses(a, b)))), undefined, 0)
    }
  }
  const groups = new Map<string, Editable[]>()
  for (const e of items) {
    const key = e.customData?.board.layoutGroupId
    if (key) groups.set(key, [...groups.get(key) ?? [], e])
  }
  for (const [id, group] of groups) {
    for (const frameId of new Set(group.map(e => e.frameId ?? null))) {
      const peers = group.filter(e => mark(e) && (e.frameId ?? null) === frameId && !['connection-label', 'title'].includes(e.customData?.board.part ?? ''))
      checkPeers(peers, check)
    }
    const marks = group.filter(mark)
    if (!marks.length || group.length === 1 && group[0].type === 'text') continue
    const bounds = expand(enclosing(group), MARGIN)
    const pattern = group[0].customData?.board.pattern
    check('cluster_aspect', [id], bounds.width / bounds.height, 0.6, pattern === 'lanes' ? 3 : 2)
    check('cluster_density', [id], marks.reduce((area, e) => area + e.width * e.height, 0) / (bounds.width * bounds.height), 0.28, 0.68)
  }
  if (metrics.length) throw new LayoutQualityError(metrics, 'choose a less crowded target or split the selected layout group')
  const bounds = items.length ? expand(enclosing(items), GAP) : null
  return { elements: [], bounds }
}

function checkPeers(peers: Editable[], check: (metric: string, ids: string[], actual: number, minimum?: number, maximum?: number) => void) {
  for (const first of peers) {
    const candidates = peers.filter(second => second !== first && !second.containerId)
    const row = candidates.filter(second => second.x >= right(first) && Math.min(bottom(first), bottom(second)) > Math.max(first.y, second.y)).sort((a, b) => a.x - b.x)[0]
    const column = candidates.filter(second => second.y >= bottom(first) && Math.min(right(first), right(second)) > Math.max(first.x, second.x)).sort((a, b) => a.y - b.y)[0]
    for (const [second, axis] of [[row, 'row'], [column, 'column']] as const) {
      if (!second) continue
      const ids = [first.id, second.id]
      const delta = axis === 'row' ? Math.abs(first.y - second.y) : Math.abs(first.x - second.x)
      check(`peer_${axis}_alignment_px`, ids, delta, undefined, 2)
      check('peer_gap_px', ids, gap(first, second), 32, PEER_GAP_MAX)
    }
  }
}
