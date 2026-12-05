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
    if (Object.keys(data).length !== 1 || Object.entries(board).some(([k,v]) => !['semanticId','part','role','semanticType','pattern','layoutGroupId'].includes(k) || !isId(v))) return error()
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
export function projectScene(editor: readonly ExcalidrawElement[], baseline: Elements, known: ReadonlySet<string>): Elements {
  const list: Elements = new Map()
  for (const raw of editor) {
    if (raw.isDeleted) continue
    const e = record(raw)
    if (e.link != null) throw new Error(linkNotice)
    if (raw.type === 'image') throw new Error(imageNotice)
    const original = baseline.get(raw.id)
    const projected = Object.fromEntries(Object.entries(e).filter(([key]) => !['index','version','versionNonce','updated','isDeleted','link','customData','fixedSegments','startIsSpecial','endIsSpecial'].includes(key)))
    if (original?.customData) projected.customData = original.customData
    else if (known.has(raw.id) && e.customData && !original) projected.customData = e.customData
    if (raw.type === 'frame') {
      projected.strokeColor = '#bbb'
      projected.roughness = 0
      if (projected.name === null) delete projected.name
    }
    if (original) {
      if (Array.isArray(projected.boundElements) && !projected.boundElements.length && original.boundElements === null) projected.boundElements = null
      if (projected.locked === false && original.locked === undefined) delete projected.locked
      for (const key of ['lastCommittedPoint','startBinding','endBinding','startArrowhead','endArrowhead']) if (projected[key] === null && original[key] === undefined) delete projected[key]
      if (raw.type === 'frame' && original.name === null && projected.name === undefined) projected.name = null
    }
    if (projected.elbowed === false && original?.elbowed === undefined) delete projected.elbowed
    if (projected.elbowed && (!original?.elbowed || !equal(projected, original))) throw new Error(elbowNotice)
    if (original?.elbowed && !projected.elbowed) throw new Error(elbowNotice)
    if (list.has(raw.id)) return error()
    list.set(raw.id, parseElement(projected))
  }
  return list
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
