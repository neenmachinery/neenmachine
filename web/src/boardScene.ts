import type { restoreElements } from '@excalidraw/excalidraw'
import type { ExcalidrawElement, ExcalidrawFreeDrawElement, ExcalidrawTextElement } from '@excalidraw/excalidraw/element/types'

const types = ['rectangle', 'diamond', 'ellipse', 'line', 'arrow', 'freedraw', 'text', 'frame'] as const
type Kind = typeof types[number]
const fields = {
  rectangle: '', diamond: '', ellipse: '', frame: 'name',
  arrow: 'points lastCommittedPoint startBinding endBinding startArrowhead endArrowhead elbowed',
  line: 'points lastCommittedPoint startBinding endBinding startArrowhead endArrowhead elbowed',
  freedraw: 'points pressures simulatePressure lastCommittedPoint',
  text: 'text originalText fontSize fontFamily textAlign verticalAlign containerId autoResize lineHeight',
}
const common = 'id type x y width height angle strokeColor backgroundColor fillStyle strokeWidth strokeStyle roughness opacity groupIds frameId roundness seed boundElements locked customData'.split(' ')
export type CanonicalElement = Record<string, unknown> & {
  id: string; type: Kind; groupIds: string[]; frameId: string | null; boundElements: { id: string; type: string }[] | null
  containerId?: string | null; startBinding?: { elementId: string } | null; endBinding?: { elementId: string } | null
  customData?: { board: { layoutGroupId?: string } }
}
export type Elements = Map<string, CanonicalElement>
export const layerNotice = 'layer order is fixed in this release'
export const linkNotice = 'links are not supported on this board'
export const imageNotice = 'images are not supported on this board'
export const invalidSceneNotice = 'this scene contains unsupported or invalid board elements'
export const elbowNotice = 'elbow arrows cannot be created or reshaped on this board'

const isId = (v: unknown): v is string => typeof v === 'string' && /^[a-zA-Z0-9_-]{1,64}$/.test(v)
const record = (v: unknown): Record<string, unknown> => {
  if (!v || typeof v !== 'object' || Array.isArray(v)) throw new Error('invalid board element')
  return v as Record<string, unknown>
}
const error = (): never => { throw new Error('invalid board element') }
const number = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v)
const point = (v: unknown) => Array.isArray(v) && v.length === 2 && v.every(number)
const enumOf = (v: unknown, ...values: unknown[]) => values.includes(v)
const nullableId = (v: unknown) => v === null || isId(v)
const binding = (v: unknown) => {
  if (v === null) return true
  const b = record(v)
  return isId(b.elementId) && number(b.focus) && number(b.gap) && (b.fixedPoint === undefined || b.fixedPoint === null || point(b.fixedPoint)) && Object.keys(b).every(k => ['elementId', 'focus', 'gap', 'fixedPoint'].includes(k))
}
function validBoardMetadata(field: string, value: unknown): boolean {
  if (field === 'legacyShape') return enumOf(value, 'box', 'ellipse', 'diamond', 'database')
  if (field === 'legacyDirection') return enumOf(value, 'right', 'down')
  if (field === 'legacyGroups') {
    const groups = Object.entries(record(value))
    return groups.length > 0 && groups.length <= 50 && groups.every(([id, label]) => /^[a-z][a-z0-9_-]{0,47}$/.test(id) && typeof label === 'string' && [...label].length <= 500)
  }
  return ['semanticId','part','role','semanticType','pattern','layoutGroupId'].includes(field) && isId(value)
}
export function parseElement(value: unknown): CanonicalElement {
  const e = record(value)
  if (!isId(e.id) || !types.includes(e.type as Kind)) return error()
  const type = e.type as Kind
  if (Object.keys(e).some(k => !common.includes(k) && !fields[type].split(' ').includes(k))) return error()
  if (!['x', 'y', 'width', 'height', 'angle', 'strokeWidth', 'roughness', 'opacity', 'seed'].every(k => number(e[k])) || !['strokeColor', 'backgroundColor'].every(k => typeof e[k] === 'string') || (e.locked !== undefined && typeof e.locked !== 'boolean') || !nullableId(e.frameId) || !Array.isArray(e.groupIds) || !e.groupIds.every(isId) || !enumOf(e.fillStyle, 'solid', 'hachure', 'cross-hatch', 'zigzag') || !enumOf(e.strokeStyle, 'solid', 'dashed', 'dotted')) return error()
  if (e.roundness !== null) { const r = record(e.roundness); if (!enumOf(r.type, 1, 2, 3) || (r.value !== undefined && !number(r.value)) || Object.keys(r).some(k => k !== 'type' && k !== 'value')) return error() }
  if (e.boundElements !== null && (!Array.isArray(e.boundElements) || !e.boundElements.every(v => { const b = record(v); return isId(b.id) && enumOf(b.type, 'text', 'arrow') && Object.keys(b).length === 2 }))) return error()
  if (e.customData !== undefined) {
    const data = record(e.customData); const board = record(data.board)
    if (Object.keys(data).length !== 1 || Object.entries(board).some(([k,v]) => !validBoardMetadata(k, v))) return error()
  }
  if (type === 'line' || type === 'arrow' || type === 'freedraw') {
    if (!Array.isArray(e.points) || !e.points.length || !e.points.every(point) || (e.lastCommittedPoint !== undefined && e.lastCommittedPoint !== null && !point(e.lastCommittedPoint))) return error()
    if (type === 'freedraw') {
      if (typeof e.simulatePressure !== 'boolean' || !Array.isArray(e.pressures) || !e.pressures.every(number)) return error()
    } else {
      for (const k of ['startBinding','endBinding']) if (e[k] !== undefined && !binding(e[k])) return error()
      for (const k of ['startArrowhead','endArrowhead']) if (!enumOf(e[k], undefined, null, 'arrow', 'bar', 'dot', 'triangle', 'triangle_outline', 'circle', 'circle_outline', 'diamond', 'diamond_outline', 'crowfoot_one', 'crowfoot_many', 'crowfoot_one_or_many')) return error()
      if (e.elbowed !== undefined && typeof e.elbowed !== 'boolean') return error()
    }
  }
  if (type === 'text' && (typeof e.text !== 'string' || typeof e.originalText !== 'string' || !number(e.fontSize) || !number(e.fontFamily) || !number(e.lineHeight) || typeof e.autoResize !== 'boolean' || !nullableId(e.containerId) || !enumOf(e.textAlign, 'left','center','right') || !enumOf(e.verticalAlign, 'top','middle','bottom'))) return error()
  if (type === 'frame' && e.name != null && typeof e.name !== 'string') return error()
  return e as CanonicalElement
}
const stable = (value: unknown): unknown => Array.isArray(value) ? value.map(stable) : value && typeof value === 'object' ? Object.fromEntries(Object.entries(record(value)).sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0).map(([k,v]) => [k,stable(v)])) : value
export const equal = (a: unknown, b: unknown) => a === b || JSON.stringify(stable(a)) === JSON.stringify(stable(b))
function projectElement(e: Record<string, unknown>, original?: CanonicalElement, known = false) {
  const projected = Object.fromEntries(Object.entries(e).filter(([key]) => !['index','version','versionNonce','updated','isDeleted','link','customData','fixedSegments','startIsSpecial','endIsSpecial'].includes(key)))
  if (original?.customData) projected.customData = original.customData
  else if (known && e.customData && !original) projected.customData = e.customData
  if (e.type === 'frame') {
    projected.strokeColor = '#bbb'
    projected.roughness = 0
    if (projected.name === null) delete projected.name
  }
  if (original) {
    if (Array.isArray(projected.boundElements) && !projected.boundElements.length && original.boundElements === null) projected.boundElements = null
    if (projected.locked === false && original.locked === undefined) delete projected.locked
    for (const key of ['lastCommittedPoint','startBinding','endBinding','startArrowhead','endArrowhead']) if (projected[key] === null && original[key] === undefined) delete projected[key]
    if (e.type === 'frame' && original.name === null && projected.name === undefined) projected.name = null
  }
  if (projected.elbowed === false && original?.elbowed === undefined) delete projected.elbowed
  return projected
}

export function projectScene(editor: readonly ExcalidrawElement[], baseline: Elements, known: ReadonlySet<string>): Elements {
  const list: Elements = new Map()
  for (const raw of editor) {
    if (raw.isDeleted) continue
    const e = record(raw)
    if (e.link != null) throw new Error(linkNotice)
    if (raw.type === 'image') throw new Error(imageNotice)
    const original = baseline.get(raw.id)
    const projected = projectElement(e, original, known.has(raw.id))
    if (projected.elbowed && (!original?.elbowed || !equal(projected, original))) throw new Error(elbowNotice)
    if (original?.elbowed && !projected.elbowed) throw new Error(elbowNotice)
    if (list.has(raw.id)) return error()
    list.set(raw.id, parseElement(projected))
  }
  return list
}

type Ingress = { elements: CanonicalElement[]; issue?: never } | { issue: string; elements?: never }
export function classifyScene(input: unknown, source?: 'text'): Ingress {
  try {
    if (!Array.isArray(input) || input.length > 1000) return { issue: invalidSceneNotice }
    const raw = [...input].map(record)
    if (raw.some(e => e.type === 'image')) return { issue: imageNotice }
    if (raw.some(e => e.link != null || e.type === 'embeddable' || e.type === 'iframe')) return { issue: linkNotice }
    if (raw.some(e => e.elbowed === true)) return { issue: elbowNotice }
    const elements: Elements = new Map()
    const seen = new Set<string>()
    for (const e of raw) {
      const canonical = parseElement(projectElement(e))
      validateIngressFields(canonical)
      if (seen.has(canonical.id) || (e.isDeleted !== undefined && typeof e.isDeleted !== 'boolean')) return { issue: invalidSceneNotice }
      seen.add(canonical.id)
      if (e.isDeleted !== true) elements.set(canonical.id, canonical)
    }
    if (source !== 'text') {
      // Copies carry only their internal relationships, just like the editor's ID remapping.
      for (const e of elements.values()) {
        if (e.frameId && !elements.has(e.frameId)) e.frameId = null
        if (e.containerId && !elements.has(e.containerId)) e.containerId = null
        if (e.boundElements) e.boundElements = e.boundElements.filter(b => elements.has(b.id))
        for (const key of ['startBinding', 'endBinding'] as const) if (e[key] && !elements.has(e[key].elementId)) e[key] = null
      }
      validateRelationships(elements)
      for (const e of elements.values()) {
        for (const id of [e.containerId, e.startBinding?.elementId, e.endBinding?.elementId]) {
          if (id && enumOf(elements.get(id)?.type, 'text', 'freedraw', 'line', 'arrow')) error()
        }
        const ancestors = new Set([e.id])
        for (let parent = e.frameId; parent; parent = elements.get(parent)?.frameId ?? null) {
          if (ancestors.has(parent)) error()
          ancestors.add(parent)
        }
      }
    }
    return { elements: [...elements.values()] }
  } catch {
    return { issue: invalidSceneNotice }
  }
}

// Imported fields must also be within the durable canvas subset, not just the editor's types.
function validateIngressFields(e: CanonicalElement) {
  const between = (v: unknown, min: number, max: number) => number(v) && v >= min && v <= max
  const color = (v: unknown) => typeof v === 'string' && /^(?:transparent|#(?:[0-9a-f]{3,4}|[0-9a-f]{6}|[0-9a-f]{8}))$/i.test(v)
  const extent = 4096
  if (!between(e.x, -extent, extent) || !between(e.y, -extent, extent) || !between(e.width, 0, extent) || !between(e.height, 0, extent) || !between(e.angle, -2 * Math.PI, 2 * Math.PI) ||
      !enumOf(e.strokeWidth, 1, 2, 4) || !enumOf(e.roughness, 0, 1, 2) || !between(e.opacity, 10, 100) || Number(e.opacity) % 10 ||
      !Number.isInteger(e.seed) || !between(e.seed, 0, 2 ** 31 - 1) || !color(e.strokeColor) || !color(e.backgroundColor) ||
      new Set(e.groupIds).size !== e.groupIds.length || (e.boundElements && new Set(e.boundElements.map(b => `${b.type}:${b.id}`)).size !== e.boundElements.length)) error()
  if (e.roundness !== null) {
    const r = record(e.roundness)
    const expected = e.type === 'rectangle' ? 3 : enumOf(e.type, 'diamond', 'line', 'arrow') ? 2 : null
    if (r.type !== expected || Object.keys(r).length !== 1) error()
  }
  if (e.type === 'frame' && (e.backgroundColor !== 'transparent' || e.fillStyle !== 'solid' || e.strokeWidth !== 2 || e.strokeStyle !== 'solid' || e.opacity !== 100 || (typeof e.name === 'string' && [...e.name].length > 500))) error()
  if (e.type === 'text') {
    const text = (v: unknown) => typeof v === 'string' && !!v.trim() && !/[\r\t]/.test(v) && [...v].length <= 5000
    const heights = new Map([[4, 1.25], [5, 1.25], [6, 1.35], [8, 1.15]])
    if (!text(e.text) || !text(e.originalText) || !between(e.fontSize, 1, 512) || e.lineHeight !== heights.get(Number(e.fontFamily))) error()
  }
  if (Array.isArray(e.points)) {
    const within = (p: unknown[]) => p.every(v => between(v, -extent, extent))
    const [first] = e.points
    if (e.points.length < 2 || e.points.length > 20_000 || !e.points.every(within) || !e.points.some(p => p[0] !== first[0] || p[1] !== first[1])) error()
    if (Array.isArray(e.lastCommittedPoint) && !within(e.lastCommittedPoint)) error()
    if (e.type === 'freedraw') {
      const pressures = e.pressures as number[]
      if (pressures.length !== (e.simulatePressure ? 0 : e.points.length) || !pressures.every(v => between(v, 2.2250738585072014e-308, 1))) error()
    }
    for (const b of [e.startBinding, e.endBinding]) if (b) {
      const fields = record(b)
      if (!between(fields.focus, -1, 1) || !between(fields.gap, 0, extent) || (Array.isArray(fields.fixedPoint) && !fields.fixedPoint.every(v => between(v, 0, 1)))) error()
    }
  }
}
function relations(e: CanonicalElement) {
  return [e.frameId, e.containerId, e.startBinding?.elementId, e.endBinding?.elementId, ...(e.boundElements ?? []).map(b => b.id)].filter((id): id is string => !!id)
}
export function validateRelationships(elements: Elements) {
  for (const e of elements.values()) {
    if (relations(e).some(id => id === e.id || !elements.has(id))) error()
    if (e.frameId && elements.get(e.frameId)?.type !== 'frame') error()
    if (e.containerId && !elements.get(e.containerId)?.boundElements?.some(b => b.type === 'text' && b.id === e.id)) error()
    for (const b of e.boundElements ?? []) {
      const dependent = elements.get(b.id)
      if (dependent?.type !== b.type || (b.type === 'text' ? dependent.containerId !== e.id : dependent.startBinding?.elementId !== e.id && dependent.endBinding?.elementId !== e.id)) error()
    }
    for (const b of [e.startBinding,e.endBinding]) if (b && !elements.get(b.elementId)?.boundElements?.some(ref => ref.type === 'arrow' && ref.id === e.id)) error()
  }
}
export function closure(start: Iterable<string>, ...scenes: Elements[]) {
  const edges = new Map<string, Set<string>>()
  const connect = (a: string, b: string) => { const next = edges.get(a) ?? new Set<string>(); next.add(b); edges.set(a, next) }
  for (const scene of scenes) {
    const members = new Map<string, string>()
    for (const e of scene.values()) {
      for (const other of relations(e)) { connect(e.id, other); connect(other,e.id) }
      const layout = e.customData?.board.layoutGroupId
      for (const group of [...e.groupIds.map(id => `group:${id}`), ...(layout ? [`layout:${layout}`] : [])]) {
        const first = members.get(group)
        if (first) { connect(first,e.id); connect(e.id,first) }
        else members.set(group,e.id)
      }
    }
  }
  const seen = new Set(start)
  for (const id of seen) for (const other of edges.get(id) ?? []) seen.add(other)
  return seen
}
export const changedIds = (a: Elements, b: Elements) => [...new Set([...a.keys(), ...b.keys()])].filter(id => !equal(a.get(id), b.get(id)))
// Excalidraw brands these numbers and tuples at the type level only.
const localPoint = (v: unknown): ExcalidrawFreeDrawElement['points'][number] => {
  if (!Array.isArray(v) || v.length !== 2 || !number(v[0]) || !number(v[1])) return error()
  const xy: [number, number] = [v[0], v[1]]
  return xy as ExcalidrawFreeDrawElement['points'][number]
}
const numeric = (v: unknown) => number(v) ? v : error()
const string = (v: unknown) => typeof v === 'string' ? v : error()
const boolean = (v: unknown) => typeof v === 'boolean' ? v : error()
const oneOf = <T extends string | number>(value: unknown, ...values: T[]): T => values.find(item => item === value) ?? error()

function editorElement(e: CanonicalElement, version: number): ExcalidrawElement {
  const round = e.roundness === null ? null : record(e.roundness)
  const base = {
    ...e, version, versionNonce: 0, updated: 0, isDeleted: false, index: null, link: null,
    x: numeric(e.x), y: numeric(e.y), width: numeric(e.width), height: numeric(e.height),
    angle: numeric(e.angle) as ExcalidrawElement['angle'], seed: numeric(e.seed),
    strokeColor: string(e.strokeColor), backgroundColor: string(e.backgroundColor),
    fillStyle: oneOf(e.fillStyle, 'solid', 'hachure', 'cross-hatch', 'zigzag'),
    strokeStyle: oneOf(e.strokeStyle, 'solid', 'dashed', 'dotted'),
    strokeWidth: numeric(e.strokeWidth), roughness: numeric(e.roughness), opacity: numeric(e.opacity),
    locked: e.locked === undefined ? false : boolean(e.locked),
    roundness: round && { ...round, type: oneOf(round.type, 1, 2, 3), ...(round.value === undefined ? {} : { value: numeric(round.value) }) },
    boundElements: e.boundElements?.map(ref => ({ ...ref, type: oneOf(ref.type, 'text', 'arrow') })) ?? null,
  }
  switch (e.type) {
    case 'rectangle': return { ...base, type: e.type }
    case 'diamond': return { ...base, type: e.type }
    case 'ellipse': return { ...base, type: e.type }
    case 'frame': return { ...base, type: e.type, name: e.name == null ? null : string(e.name) }
    case 'text': return {
      ...base, type: e.type, text: string(e.text), originalText: string(e.originalText),
      fontSize: numeric(e.fontSize), fontFamily: numeric(e.fontFamily), autoResize: boolean(e.autoResize),
      textAlign: oneOf(e.textAlign, 'left', 'center', 'right'), verticalAlign: oneOf(e.verticalAlign, 'top', 'middle', 'bottom'),
      containerId: e.containerId ?? null, lineHeight: numeric(e.lineHeight) as ExcalidrawTextElement['lineHeight'],
    }
    default: {
      const points = Array.isArray(e.points) ? e.points.map(localPoint) : error()
      const lastCommittedPoint = e.lastCommittedPoint == null ? null : localPoint(e.lastCommittedPoint)
      if (e.type === 'freedraw') return {
        ...base, type: e.type, points, lastCommittedPoint, simulatePressure: boolean(e.simulatePressure),
        pressures: Array.isArray(e.pressures) ? e.pressures.map(numeric) : error(),
      }
      const bind = (v: CanonicalElement['startBinding']) => v == null ? null : { ...v, focus: numeric(record(v).focus), gap: numeric(record(v).gap) }
      const head = (v: unknown) => v == null ? null : oneOf(v, 'arrow', 'bar', 'dot', 'triangle', 'triangle_outline', 'circle', 'circle_outline', 'diamond', 'diamond_outline', 'crowfoot_one', 'crowfoot_many', 'crowfoot_one_or_many')
      return { ...base, type: e.type, points, lastCommittedPoint, startBinding: bind(e.startBinding), endBinding: bind(e.endBinding), startArrowhead: head(e.startArrowhead), endArrowhead: head(e.endArrowhead) }
    }
  }
}
export function hydrate(restore: typeof restoreElements, scene: Elements, revisions: ReadonlyMap<string, number>, current: readonly ExcalidrawElement[] = []) {
  const existing = new Map(current.map(e => [e.id, e]))
  const elements = [...scene.values()].map(e => editorElement(e, revisions.get(e.id) ?? 1))
  return restore(elements, null).map((e, i) => {
    const old = existing.get(e.id)
    const source = record(elements[i])
    if (old && !old.isDeleted && equal(Object.fromEntries(Object.keys(source).filter(k => !['version','versionNonce','updated','index'].includes(k)).map(k => [k, record(old)[k]])), Object.fromEntries(Object.entries(source).filter(([k]) => !['version','versionNonce','updated','index'].includes(k)))) && old.index === e.index) return old
    return e
  })
}
