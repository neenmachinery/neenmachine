import { expect, test } from 'bun:test'
import { layoutBoard, type LayoutItem, type SemanticDocument } from '../src/boardLayout'

const nestedDocument: SemanticDocument = {
  format: 'board/v1',
  items: [
    { kind: 'container', id: 'platform', label: 'Platform', direction: 'down', parent: 'root' },
    { kind: 'node', id: 'web', label: 'Web', shape: 'box', parent: 'platform' },
    { kind: 'node', id: 'api', label: 'API', shape: 'box', parent: 'platform' },
    { kind: 'group', id: 'request-path', label: 'request path', members: ['web', 'api'] },
    { kind: 'connection', id: 'request', from: 'web', to: 'api' },
  ],
}

const geometryById = (items: LayoutItem[]): Map<string, LayoutItem> => new Map(items.map(item => [item.id, item]))

function expectOnBoundary(point: [number, number], node: LayoutItem): void {
  // The compositor rounds endpoints to whole pixels.
  const tolerance = 1
  const [x, y] = point
  const insideSpan = x >= node.x - tolerance && x <= node.x + node.width + tolerance
    && y >= node.y - tolerance && y <= node.y + node.height + tolerance
  const boundaryDistance = Math.min(
    Math.abs(x - node.x),
    Math.abs(x - (node.x + node.width)),
    Math.abs(y - node.y),
    Math.abs(y - (node.y + node.height)),
  )
  expect(insideSpan).toBe(true)
  expect(boundaryDistance).toBeLessThanOrEqual(tolerance)
}

function expectNestedInvariants(document: SemanticDocument, items: LayoutItem[]): void {
  const geometry = geometryById(items)
  for (const item of document.items) {
    if (item.kind === 'node' || item.kind === 'text' || item.kind === 'container') {
      if (item.parent === 'root') continue
      const child = geometry.get(item.id)!
      const parent = geometry.get(item.parent)!
      expect(child.x).toBeGreaterThanOrEqual(parent.x)
      expect(child.y).toBeGreaterThanOrEqual(parent.y)
      expect(child.x + child.width).toBeLessThanOrEqual(parent.x + parent.width)
      expect(child.y + child.height).toBeLessThanOrEqual(parent.y + parent.height)
    }
    if (item.kind === 'connection') {
      const connection = geometry.get(item.id)!
      expectOnBoundary(connection.points![0], geometry.get(item.from)!)
      expectOnBoundary(connection.points!.at(-1)!, geometry.get(item.to)!)
    }
  }
}

test('framed graph geometry uses one absolute root coordinate system', async () => {
  const first = await layoutBoard(nestedDocument)
  const second = await layoutBoard(nestedDocument)

  expect(second).toEqual(first)
  expect(first.items.map(item => item.id)).toEqual(nestedDocument.items.map(item => item.id))
  for (const item of first.items) for (const value of [item.x, item.y, item.width, item.height]) expect(Number.isInteger(value)).toBe(true)
  expectNestedInvariants(nestedDocument, first.items)
})

test('empty document has no geometry', async () => {
  expect(await layoutBoard({ format: 'board/v1', items: [] })).toEqual({ anchor: null, items: [], bounds: null })
})
