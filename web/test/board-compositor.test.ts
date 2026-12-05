import { expect, test } from 'bun:test'
import { fileURLToPath } from 'node:url'
import { composeCluster, materializeCluster, CONNECTION_LABEL_MAX_DISTANCE_PX, LayoutQualityError, type ComposeRequest, type Rect } from '../src/boardCompositor'
import { boardFont } from '../src/boardFont'
import { layoutBoard, type SemanticDocument } from '../src/boardLayout'
import { renderBoard } from '../src/boardRasterCli'
import { loadBoardVisualFixture } from '../check/board-visual-fixture'

const folder = new URL('../../services/board/tests/fixtures/visual/', import.meta.url)
const names = ['flow-long-labels', 'stack-mixed-human', 'cluster-dense-neighbors', 'compare-unicode', 'lanes-connections']
for (const name of names) test(`${name}: candidate geometry and exact production PNG`, async () => {
  const { elements, bounds, human } = await loadBoardVisualFixture(name)
  expect(elements.length).toBeGreaterThan(1)
  expect(bounds).not.toBeNull()
  for (const element of elements) {
    if (element.customData.board.part === 'connection-label') {
      const arrow = elements.find(e => e.id === `${element.customData.board.semanticId}:connection`)!
      expectAttached(element, arrow)
    }
    const owner = elements.find(e => e.id === element.containerId)
    if (owner) {
      expect(owner.boundElements).toContainEqual({ id: element.id, type: 'text' })
      expect(element.x - owner.x).toBeGreaterThanOrEqual(12)
      expect(element.y - owner.y).toBeGreaterThanOrEqual(10)
      expect(owner.x + owner.width - element.x - element.width).toBeGreaterThanOrEqual(12)
      expect(owner.y + owner.height - element.y - element.height).toBeGreaterThanOrEqual(10)
      expect(owner.width / owner.height).toBeGreaterThanOrEqual(1)
      expect(owner.width / owner.height).toBeLessThanOrEqual(4)
    }
    if (element.type === 'arrow') for (const key of ['startBinding', 'endBinding']) {
      const { elementId } = element[key] as { elementId: string }
      expect(elements.find(e => e.id === elementId)?.boundElements).toContainEqual({ id: element.id, type: 'arrow' })
    }
  }
  if (name === 'lanes-connections') {
    const arrow = elements.find(e => e.id === 'e1:connection')!
    const label = elements.find(e => e.id === 'e1:connection-label')!
    expect(Math.abs(label.y + label.height / 2 - arrow.y - arrow.height / 2)).toBeLessThanOrEqual(1)
  }
  if (name === 'flow-long-labels') {
    const arrow = elements.find(e => e.id === 'submit:connection')!
    const label = elements.find(e => e.id === 'submit:connection-label')!
    expect(label.text).toBe('submit')
    expect(arrow.points).toEqual([[0, 0], [0, 48]])
    expectAttached(label, arrow)
  }
  if (name === 'stack-mixed-human') expect(elements.every(e => e.strokeColor === '#24425a' && e.roughness === 1)).toBe(true)
  if (name === 'cluster-dense-neighbors') expect(bounds!.y).toBeGreaterThanOrEqual(148)
  if (name === 'compare-unicode') expect(elements.some(e => e.text === 'Entrée rapide\nMode guidé')).toBe(true)
  const png = new URL(`${name}.png`, folder)
  const { png: actual } = await renderBoard(new TextEncoder().encode(JSON.stringify({ elements: [...human, ...elements], font_path: fileURLToPath(boardFont), scale: 2 })), true)
  if (process.env.UPDATE_BOARD_GOLDENS === '1') await Bun.write(png, actual)
  else expect(Buffer.from(actual).equals(Buffer.from(await Bun.file(png).arrayBuffer()))).toBe(true)
})

test('v1 adapter and direct compositor use identical element geometry', async () => {
  const { request, human } = await Bun.file(new URL('flow-long-labels.json', folder)).json()
  const document: SemanticDocument = { format: 'board/v1', items: [
    { id: 'hi', kind: 'node', parent: 'root', label: 'hello back from zeta', shape: 'box' },
    { id: 'note', kind: 'node', parent: 'root', label: 'your turn again whenever you like', shape: 'ellipse' },
    { id: 'c1', kind: 'connection', from: 'hi', to: 'note' },
  ] }
  const context = { neighbors: human }
  const geometry = (element: Record<string, unknown>) => [element.type, element.x, element.y, element.width, element.height, element.points, element.text]
  const direct = await composeCluster(request, context)
  const adapted = await layoutBoard(document, context)
  expect(adapted.elements!.map(geometry)).toEqual(direct.elements.map(geometry))
})

test('exact quality metrics reject long labels and blocked placement, not irregular human context', async () => {
  const request: ComposeRequest = { id: 'test', pattern: 'stack', items: [{ id: 'a', kind: 'node', text: 'one\ntwo\nthree\nfour' }] }
  try { await composeCluster(request, { neighbors: [] }); throw new Error('accepted fourth line') }
  catch (error) {
    expect(error).toBeInstanceOf(LayoutQualityError)
    expect((error as LayoutQualityError).metrics).toContainEqual({ metric: 'label_lines', ids: ['a'], actual: 4, minimum: 1, maximum: 3 })
  }
  const neighbors = [{id: 'frame', x: 0, y: 0, width: 96, height: 80}]
  request.items = [{ id: 'a', kind: 'node', text: 'short' }]
  request.placement = { side: 'inside', anchors: ['frame'] }
  await expect(composeCluster(request, { neighbors })).rejects.toMatchObject({ metrics: [{ metric: 'inside_overflow', ids: ['test'], actual: 1, maximum: 0 }] })
})

test('a three-line connection label fails the bounded typography gate with the connection ID', async () => {
  const request: ComposeRequest = { id: 'too-many-lines', pattern: 'flow', items: [
    { id: 'draft', kind: 'node', text: 'Draft proposal' },
    { id: 'review', kind: 'node', text: 'Review decision' },
    { id: 'submit', kind: 'connection', from: 'draft', to: 'review', label: 'one\ntwo\nthree' },
  ] }
  await expect(composeCluster(request, { neighbors: [] })).rejects.toMatchObject({
    metrics: [{ metric: 'label_lines', ids: ['submit'], actual: 3, maximum: 2 }],
    fix: 'shorten the connection label or split the layout into groups with clearer routes',
  })
})

type ComposedElement = Awaited<ReturnType<typeof composeCluster>>['elements'][number]
type Point = [number, number]

// Distance to the box is convex along each finite segment (including diagonals).
function distanceToShaft(label: Rect, arrow: ComposedElement) {
  const points = arrow.points as Point[]
  return Math.min(...points.slice(1).map(([x, y], i) => {
    const [ax, ay] = points[i]
    const distance = (t: number) => {
      const px = arrow.x + ax + t * (x - ax), py = arrow.y + ay + t * (y - ay)
      return Math.hypot(Math.max(label.x - px, px - label.x - label.width, 0), Math.max(label.y - py, py - label.y - label.height, 0))
    }
    let low = 0, high = 1
    for (let step = 0; step < 40; step++) {
      const left = (2 * low + high) / 3, right = (low + 2 * high) / 3
      if (distance(left) < distance(right)) high = right
      else low = left
    }
    return Math.min(distance(0), distance(1), distance((low + high) / 2))
  }))
}

function expectAttached(label: ComposedElement, arrow: ComposedElement) {
  const distance = distanceToShaft(label, arrow)
  expect(distance).toBeGreaterThan(0)
  expect(distance).toBeLessThanOrEqual(CONNECTION_LABEL_MAX_DISTANCE_PX)
}

const routeCases = [
  { route: 'vertical', pairs: ['ad', 'be'] },
  { route: 'horizontal', pairs: ['ab', 'de'] },
  { route: 'diagonal', pairs: ['ae', 'dh'] },
  { route: 'elbow', pairs: ['ac', 'df'] },
] as const
const gapCases = [
  { gap: 'short', px: 32 },
  { gap: 'default minimum for a tight flow', px: 48 },
  { gap: 'long', px: 64 },
] as const
const labelCases = [{ length: 'short', label: 'go' }, { length: 'long', label: 'go now' }] as const

for (const { route, pairs } of routeCases) for (const { gap, px } of gapCases) {
  for (const { length, label } of labelCases) for (const count of [1, 2]) {
    test(`attachment: ${route}, ${gap} (${px} px), ${length} label, ${count} connection(s)`, async () => {
      const id = 'route-table'
      const nodes: ComposeRequest['items'] = [...'abcdefghi'].map(id => ({ id, kind: 'node', text: `Step ${id}` }))
      const connections = pairs.slice(0, count).map(([from, to], i) => ({ id: `edge${i}`, kind: 'connection' as const, from, to, label }))
      // Coherent neighbors set the public compositor's starting grid gap.
      const neighbors = [0, 1].map(i => ({ id: `n${i}`, type: 'rectangle', x: 1000 + i * (160 + px), y: 1000, width: 160, height: 80 }))
      const { elements } = await composeCluster({ id, pattern: 'flow', items: [...nodes, ...connections] }, { neighbors })
      const arrows = elements.filter(e => e.type === 'arrow')
      expect(arrows).toHaveLength(count)
      expect(elements.filter(e => e.customData.board.part === 'connection-label')).toHaveLength(count)
      for (const { id: edge, from, to } of connections) {
        const arrow = elements.find(e => e.id === `${edge}:connection`)!
        const text = elements.find(e => e.id === `${edge}:connection-label`)!
        const points = arrow.points as Point[]
        const [dx, dy] = points[1]
        expect(points.length > 2 ? 'elbow' : dx === 0 ? 'vertical' : dy === 0 ? 'horizontal' : 'diagonal').toBe(route)
        expectAttached(text, arrow)
        for (const other of arrows.filter(e => e !== arrow)) expect(distanceToShaft(text, other)).toBeGreaterThan(CONNECTION_LABEL_MAX_DISTANCE_PX)
        expect(text.originalText).toBe(label)
        expect(text.customData.board).toEqual({ semanticId: edge, part: 'connection-label', role: 'muted', layoutGroupId: id })
        expect(arrow.customData.board).toEqual({ semanticId: edge, part: 'connection', role: 'connection', layoutGroupId: id })
        expect(arrow.startBinding).toMatchObject({ elementId: `${from}:node` })
        expect(arrow.endBinding).toMatchObject({ elementId: `${to}:node` })
        for (const endpoint of [from, to]) expect(elements.find(e => e.id === `${endpoint}:node`)?.boundElements).toContainEqual({ id: arrow.id, type: 'arrow' })
        if (route === 'horizontal' && length === 'long') {
          expect(text.text).toBe('go\nnow')
          expect(dx).toBe(64)
        }
      }
    })
  }
}

function bridge(request: ComposeRequest, context = { neighbors: [] }) {
  const result = Bun.spawnSync([process.execPath, fileURLToPath(new URL('../src/boardLayoutCli.ts', import.meta.url))], {
    stdin: Buffer.from(JSON.stringify({ request, context })), timeout: 10_000,
  })
  expect(result.exitCode, result.stderr.toString()).toBe(0)
  return JSON.parse(result.stdout.toString())
}

test('production bridge returns direct compositor geometry with editable bindings and metadata', async () => {
  const request: ComposeRequest = { id: 'direct', pattern: 'stack', items: [{ id: 'a', kind: 'node', text: 'ready' }, { id: 'b', kind: 'node', text: 'done' }, { id: 'next', kind: 'connection', from: 'a', to: 'b' }] }
  const context = { neighbors: [] }
  const expected = await composeCluster(request, context)
  const output = bridge(request, context)
  expect(output).toEqual(JSON.parse(JSON.stringify(expected)))
  expect(output.elements.every((element: { locked: boolean }) => !element.locked)).toBe(true)
  expect(output.elements.find((element: { id: string }) => element.id === 'a:node')?.boundElements).toContainEqual({ id: 'next:connection', type: 'arrow' })
}, 15_000)

test('production bridge preserves exact quality metrics and fix', async () => {
  const request: ComposeRequest = { id: 'bad', pattern: 'stack', items: [{ id: 'a', kind: 'node', text: 'one\ntwo\nthree\nfour' }] }
  try {
    await composeCluster(request, { neighbors: [] })
    throw new Error('quality gate accepted a four-line card')
  } catch (error) {
    if (!(error instanceof LayoutQualityError)) throw error
    expect(bridge(request)).toEqual(JSON.parse(JSON.stringify({ quality: { metrics: error.metrics, fix: error.fix } })))
  }
}, 15_000)


test('stored connection text survives when it cannot fit an agent label slot', async () => {
  const label = 'word '.repeat(38).trim()
  const request = { id: 'saved', pattern: 'flow', items: [
    { kind: 'node', id: 'a', text: 'a' },
    { kind: 'node', id: 'b', text: 'b' },
    { kind: 'connection', id: 'edge', from: 'a', to: 'b', label },
  ] } as const
  const input = { ...request, items: [...request.items] }
  const context = { neighbors: [] }
  await expect(composeCluster(input, context)).rejects.toBeInstanceOf(LayoutQualityError)
  const scene = await materializeCluster(input, context)
  expect(scene.elements.find(e => e.id === 'edge:connection-label')?.originalText).toBe(label)
})
