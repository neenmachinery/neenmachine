import { expect, test } from 'bun:test'
import { layoutBoard, type SemanticDocument } from '../src/boardLayout'

const document: SemanticDocument = {
  format: 'board/v1',
  items: [
    { kind: 'container', id: 'system', label: 'system', direction: 'right', parent: 'root' },
    { kind: 'node', id: 'web', label: 'web', shape: 'box', parent: 'system' },
    { kind: 'node', id: 'api', label: 'api', shape: 'box', parent: 'system' },
    { kind: 'text', id: 'note', text: 'tailnet only', parent: 'system' },
    { kind: 'group', id: 'services', label: 'services', members: ['web', 'api'] },
    { kind: 'connection', id: 'request', from: 'web', to: 'api', label: 'JSON' },
  ],
}

test('layout is integer-valued and byte-deterministic', async () => {
  const first = await layoutBoard(document)
  const second = await layoutBoard(structuredClone(document))
  expect(JSON.stringify(second)).toBe(JSON.stringify(first))
  expect(first.items.map(item => item.id)).toEqual(document.items.map(item => item.id))
  for (const item of first.items) for (const value of [item.x, item.y, item.width, item.height]) expect(Number.isInteger(value)).toBe(true)
})

test('empty document has no geometry', async () => {
  expect(await layoutBoard({ format: 'board/v1', items: [] })).toEqual({ items: [], bounds: null })
})

test('text dimensions use pinned-font worst-case width and normalized tabs', async () => {
  const result = await layoutBoard({
    format: 'board/v1',
    items: [{ kind: 'text', id: 'tab', text: '\t', parent: 'root' }],
  })
  expect(result.items[0].width).toBe(260)
})
