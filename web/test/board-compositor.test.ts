import { expect, test } from 'bun:test'
import { fileURLToPath } from 'node:url'
import { composeCluster, LayoutQualityError, type ComposeRequest } from '../src/boardCompositor'
import { boardFont } from '../src/boardFont'
import { layoutBoard, type SemanticDocument } from '../src/boardLayout'
import { renderBoard } from '../src/boardRasterCli'

const folder = new URL('../../services/board/tests/fixtures/visual/', import.meta.url)
const names = ['flow-long-labels', 'stack-mixed-human', 'cluster-dense-neighbors', 'compare-unicode', 'lanes-connections']
for (const name of names) test(`${name}: candidate geometry and exact production PNG`, async () => {
  const { request, human } = await Bun.file(new URL(`${name}.json`, folder)).json()
  const result = await composeCluster(request, { neighbors: human })
  const { elements, bounds } = result
  expect(elements.length).toBeGreaterThan(1)
  expect(bounds).not.toBeNull()
  for (const element of elements) {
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
    expect(Math.min(Math.abs(arrow.x - label.x - label.width), Math.abs(arrow.x - label.x))).toBeLessThanOrEqual(8)
    expect(Math.abs(label.y + label.height / 2 - arrow.y - arrow.height / 2)).toBeLessThanOrEqual(1)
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
