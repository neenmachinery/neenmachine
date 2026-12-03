import type { LayoutItem, SemanticDocument, SemanticItem } from './boardLayout'

export const isHumanElementType = (type: unknown) => type === 'rectangle' || type === 'text' || type === 'freedraw'
const CANONICAL_TYPES = new Set(['freedraw', 'text', 'rectangle', 'ellipse', 'diamond', 'line', 'arrow', 'frame'])
const TRANSIENT = new Set(['version', 'versionNonce', 'updated', 'index', 'isDeleted'])
const COMMON = [
  'id', 'type', 'x', 'y', 'width', 'height', 'angle', 'strokeColor', 'backgroundColor', 'fillStyle',
  'strokeWidth', 'strokeStyle', 'roughness', 'opacity', 'seed', 'groupIds', 'frameId', 'roundness',
  'boundElements', 'locked',
]
const BY_TYPE: Record<string, string[]> = {
  rectangle: [], ellipse: [], diamond: [], frame: ['name'],
  text: ['fontSize', 'fontFamily', 'text', 'textAlign', 'verticalAlign', 'containerId', 'originalText', 'autoResize', 'lineHeight'],
  line: ['points', 'lastCommittedPoint', 'startBinding', 'endBinding', 'startArrowhead', 'endArrowhead', 'elbowed'],
  arrow: ['points', 'lastCommittedPoint', 'startBinding', 'endBinding', 'startArrowhead', 'endArrowhead', 'elbowed'],
  freedraw: ['points', 'lastCommittedPoint', 'pressures', 'simulatePressure'],
}

export const AGENT_ID_PREFIX = '__nm_board_agent__'
const clone = (value: unknown) => JSON.parse(JSON.stringify(value))

export function canonicalizeHumanElements(input: unknown): Record<string, unknown>[] {
  const scene = canonicalizeScene(input)
  for (const element of scene) if (!isHumanElementType(element.type)) throw new Error(`unsupported human element: ${element.id} (${element.type}); remove it before saving`)
  return scene
}

function canonicalizeScene(input: unknown): Record<string, unknown>[] {
  if (!Array.isArray(input) || input.length > 1000) throw new Error('scene must contain at most 1000 elements')
  const active = input.filter(raw => !raw || typeof raw !== 'object' || (raw as Record<string, unknown>).isDeleted !== true)
  const ids = new Set<string>()
  const canonical = active.map((raw, index) => {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) throw new Error(`element ${index} must be an object`)
    const element = raw as Record<string, unknown>
    if (typeof element.id !== 'string' || !/^[A-Za-z0-9_-]{1,64}$/.test(element.id) || element.id.startsWith(AGENT_ID_PREFIX) || ids.has(element.id)) throw new Error(`element ${index} has invalid id`)
    if (typeof element.type !== 'string' || !CANONICAL_TYPES.has(element.type)) throw new Error(`element ${index} has unsupported type`)
    if (element.link != null || element.fileId != null || element.customData != null) throw new Error(`element ${index} has unsupported external content`)
    ids.add(element.id)
    const fields = new Set([...COMMON, ...BY_TYPE[element.type]])
    for (const key of Object.keys(element)) if (!fields.has(key) && !TRANSIENT.has(key) && !['link', 'fileId', 'customData'].includes(key)) throw new Error(`element ${index} has unknown field ${key}`)
    const output: Record<string, unknown> = {}
    for (const field of fields) if (element[field] !== undefined) output[field] = clone(element[field])
    return output
  })
  const byId = new Map(canonical.map(element => [element.id, element]))
  for (const element of canonical) {
    for (const group of (element.groupIds as string[] | undefined) ?? []) if (typeof group !== 'string') throw new Error('group ids must be strings')
    if (element.frameId != null && !byId.has(element.frameId)) throw new Error('frame reference does not resolve')
    for (const bound of (element.boundElements as { id: string }[] | null) ?? []) if (!byId.has(bound.id)) throw new Error('bound element does not resolve')
    for (const field of ['startBinding', 'endBinding']) {
      const binding = element[field] as { elementId?: string } | null | undefined
      if (binding && (!binding.elementId || !byId.has(binding.elementId))) throw new Error('arrow binding does not resolve')
    }
  }
  return canonical
}

export function saveProofRequest(input: unknown): Record<string, unknown>[] {
  if (!input || typeof input !== 'object' || Array.isArray(input) || Object.keys(input).join(',') !== 'human_scene') throw new Error('request must contain only human_scene')
  return canonicalizeScene((input as { human_scene: unknown }).human_scene)
}

export const blockedProofInputs = [
  { id: 'bad-image', type: 'image', fileId: 'file' },
  { id: 'bad-embed', type: 'embeddable', link: 'https://example.invalid' },
  { id: 'bad-iframe', type: 'iframe', link: 'https://example.invalid' },
  { id: 'bad-magic', type: 'magicframe' },
  { id: 'bad-link', type: 'rectangle', link: 'https://example.invalid' },
  { id: 'bad-library', type: 'rectangle', customData: { libraryItem: true } },
]

const hash = async (value: string) => {
  const bytes = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(value))
  return [...new Uint8Array(bytes)].map(byte => byte.toString(16).padStart(2, '0')).join('').slice(0, 40)
}

async function common(boardId: string, semanticId: string, role: string, type: string, item: LayoutItem) {
  return {
    id: `${AGENT_ID_PREFIX}${await hash(`${boardId}\0${semanticId}\0${role}`)}`,
    customData: { board: { owner: 'agent', semanticId, role } },
    type, x: item.x, y: item.y, width: item.width, height: item.height, angle: 0,
    strokeColor: '#1f2023', backgroundColor: 'transparent', fillStyle: 'solid', strokeWidth: 1,
    strokeStyle: 'solid', roughness: 0, opacity: 100, seed: 1, groupIds: [], frameId: null,
    roundness: null, boundElements: [], locked: true,
  }
}

async function text(boardId: string, id: string, role: string, value: string, item: LayoutItem) {
  return { ...await common(boardId, id, role, 'text', item), fontSize: 20, fontFamily: 5, text: value,
    textAlign: 'left', verticalAlign: 'top', containerId: null, originalText: value, autoResize: true, lineHeight: 1.25 }
}

export async function compileAgentElements(boardId: string, document: SemanticDocument, layout: { items: LayoutItem[] }): Promise<Record<string, unknown>[]> {
  const semantic = new Map(document.items.map(item => [item.id, item]))
  const output: Record<string, unknown>[] = []
  for (const geometry of layout.items) {
    const item = semantic.get(geometry.id)
    if (!item) continue
    if (item.kind === 'connection') {
      const points = geometry.points ?? []
      if (!points.length) continue
      const originX = Math.min(...points.map(point => point[0])); const originY = Math.min(...points.map(point => point[1]))
      const lineGeometry = { ...geometry, x: originX, y: originY, width: Math.max(1, ...points.map(point => point[0] - originX)), height: Math.max(1, ...points.map(point => point[1] - originY)) }
      output.push({ ...await common(boardId, item.id, 'connection', 'arrow', lineGeometry), points: points.map(([x, y]) => [x - originX, y - originY]), lastCommittedPoint: null, startBinding: null, endBinding: null, startArrowhead: null, endArrowhead: 'arrow', elbowed: false })
      if (item.label) output.push(await text(boardId, item.id, 'connection-label', item.label, { ...geometry, width: Math.max(96, item.label.length * 14), height: 26 }))
      continue
    }
    if (item.kind === 'text') { output.push(await text(boardId, item.id, 'text', item.text, geometry)); continue }
    const type = item.kind === 'container' || item.kind === 'group' ? 'frame' : item.shape === 'ellipse' ? 'ellipse' : item.shape === 'diamond' ? 'diamond' : 'rectangle'
    const shape = await common(boardId, item.id, item.kind, type, geometry)
    if (type === 'frame') output.push({ ...shape, name: item.label, strokeColor: '#777777', strokeWidth: 2 })
    else {
      output.push(shape)
      output.push(await text(boardId, item.id, 'node-label', item.label, { ...geometry, x: geometry.x + 12, y: geometry.y + 12, width: Math.max(72, geometry.width - 24), height: 30 }))
    }
  }
  return output
}

export function semanticLabel(item: SemanticItem): string {
  if (item.kind === 'connection') return item.label ? `${item.from} to ${item.to}: ${item.label}` : `${item.from} to ${item.to}`
  return item.kind === 'text' ? item.text : item.label
}
