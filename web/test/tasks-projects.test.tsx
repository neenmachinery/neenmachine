import { expect, mock, test } from 'bun:test'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router'
import type { Project } from '../src/pages/tasksApi'
import { useGlobals } from './globals'

// The panel confirms a save by the project's id, so it must get the project as the API sent it (NM-152).
const panelItems: (Project | undefined)[] = []
mock.module('../src/pages/tasksPanels', () => ({
  ProjectPanel: ({ item }: { item?: Project }) => { panelItems.push(item); return null },
  TicketPanel: () => null, DocPanel: () => null,
}))

const media = { matches: false, addEventListener() {}, removeEventListener() {} }
useGlobals({ window: { matchMedia: () => media, addEventListener() {}, removeEventListener() {} } })
const author = { name: 'fixture', login: null }
const project: Project = { id: 'a'.repeat(32), key: 'UX', name: 'ux', description: '', archived: false, version: 1, ticket_count: 0,
  open_ticket_count: 0, doc_count: 0, arc_count: 0, created_at: '2026-12-01T10:00:00Z', updated_at: '2026-12-01T10:00:00Z', created_by: author, updated_by: author }

test('the open project panel gets the listed project with its own id, not the row key', async () => {
  const { Projects } = await import('../src/pages/tasksLists')
  renderToStaticMarkup(<MemoryRouter initialEntries={['/tasks?view=projects&id=UX']}>
    <Projects data={{ items: [project], total: 1, limit: 50, offset: 0 }} path="/projects?limit=50" q="" backFocus={{ current: null }}
      onCreated={() => {}} onDeleted={() => {}} onChanged={() => {}} />
  </MemoryRouter>)
  expect(panelItems.at(-1)).toEqual(project)
})
