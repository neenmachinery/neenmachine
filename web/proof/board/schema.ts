const TYPES = new Set(['freedraw', 'text', 'rectangle', 'ellipse', 'diamond', 'line', 'arrow', 'frame'])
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

const jsonClone = (value: unknown) => JSON.parse(JSON.stringify(value))

function canonicalizeElements(input: unknown): Record<string, unknown>[] {
  if (!Array.isArray(input) || input.length === 0 || input.length > 1000) throw new Error('scene must contain 1..1000 elements')
  const ids = new Set<string>()
  return input.map((raw, index) => {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) throw new Error(`element ${index} must be an object`)
    const element = raw as Record<string, unknown>
    if (typeof element.id !== 'string' || !/^[A-Za-z0-9_-]{1,64}$/.test(element.id) || ids.has(element.id)) throw new Error(`element ${index} has invalid id`)
    if (typeof element.type !== 'string' || !TYPES.has(element.type)) throw new Error(`element ${index} has unsupported type`)
    if (element.link != null || element.fileId != null || element.customData != null) throw new Error(`element ${index} has unsupported external content`)
    ids.add(element.id)
    const fields = new Set([...COMMON, ...BY_TYPE[element.type]])
    for (const key of Object.keys(element)) if (!fields.has(key) && !TRANSIENT.has(key) && !['link', 'fileId', 'customData'].includes(key)) throw new Error(`element ${index} has unknown field ${key}`)
    const output: Record<string, unknown> = {}
    for (const field of fields) if (element[field] !== undefined) output[field] = jsonClone(element[field])
    return output
  })
}

function validateCrossReferences(canonical: Record<string, unknown>[]): void {
  const byId = new Map(canonical.map(element => [element.id, element]))
  for (const element of canonical) {
    for (const group of (element.groupIds as string[] | undefined) ?? []) if (typeof group !== 'string') throw new Error('group ids must be strings')
    if (element.frameId != null && !byId.has(element.frameId)) throw new Error('frame reference does not resolve')
    for (const bound of (element.boundElements as { id: string; type: string }[] | null) ?? []) if (!byId.has(bound.id)) throw new Error('bound element does not resolve')
    for (const field of ['startBinding', 'endBinding']) {
      const binding = element[field] as { elementId?: string } | null | undefined
      if (binding && (!binding.elementId || !byId.has(binding.elementId))) throw new Error('arrow binding does not resolve')
    }
  }
}

export function validateCanonicalScene(input: unknown): Record<string, unknown>[] {
  const canonical = canonicalizeElements(input)
  validateCrossReferences(canonical)
  return canonical
}

export function saveProofRequest(input: unknown): Record<string, unknown>[] {
  if (!input || typeof input !== 'object' || Array.isArray(input) || Object.keys(input).join(',') !== 'human_scene') throw new Error('request must contain only human_scene')
  return validateCanonicalScene((input as { human_scene: unknown }).human_scene)
}

export const blockedProofInputs = [
  { id: 'bad-image', type: 'image', fileId: 'file' },
  { id: 'bad-embed', type: 'embeddable', link: 'https://example.invalid' },
  { id: 'bad-iframe', type: 'iframe', link: 'https://example.invalid' },
  { id: 'bad-magic', type: 'magicframe' },
  { id: 'bad-link', type: 'rectangle', link: 'https://example.invalid' },
  { id: 'bad-library', type: 'rectangle', customData: { libraryItem: true } },
]
