import { expect, test } from 'bun:test'
import { isRestoredTask, isTrashEntry } from '../src/pages/tasksApi'
import { restoredTicketView } from '../src/pages/tasksTrashQuery'

const id = 'a'.repeat(32)
const project = { id, key: 'UX', name: 'fixture' }
const identity = { id, root_type: 'ticket', title: 'fixture', key: 'UX-1', project }
const entry = { ...identity, root_id: id, deleted_at: '2026-01-01T00:00:00Z', counts: { arcs: 0, docs: 0, tickets: 1 } }

test('validates restore identities and trash batches, including legacy authors', () => {
  expect(isRestoredTask(identity)).toBe(true)
  expect(isRestoredTask({ ...identity, id: 'wrong' })).toBe(false)
  expect(isRestoredTask({ ...identity, key: null })).toBe(false)
  expect(isRestoredTask({ ...identity, root_type: 'unknown' })).toBe(false)
  expect(isTrashEntry(entry)).toBe(true)
  expect(isTrashEntry({ ...entry, deleted_by: null })).toBe(true)
  expect(isTrashEntry({ ...entry, deleted_by: { name: 'fixture', login: null } })).toBe(true)
  expect(isTrashEntry({ ...entry, deleted_by: { name: 1 } })).toBe(false)
  expect(isTrashEntry({ ...entry, deleted_at: 'bad' })).toBe(false)
  expect(isTrashEntry({ ...entry, counts: { arcs: 0, docs: -1, tickets: 1 } })).toBe(false)
  expect(isTrashEntry(null)).toBe(false)
})

test('only done and canceled tickets strictly past the seven-day horizon go to history', () => {
  const now = Date.parse('2026-01-08T00:00:00Z')
  const updated_at = '2025-12-31T23:59:59.999Z'
  expect(restoredTicketView({ status: 'done', updated_at }, now)).toBe('history')
  expect(restoredTicketView({ status: 'canceled', updated_at }, now)).toBe('history')
  expect(restoredTicketView({ status: 'todo', updated_at }, now)).toBe('active')
  expect(restoredTicketView({ status: 'done', updated_at: '2026-01-01T00:00:00Z' }, now)).toBe('active')
})
