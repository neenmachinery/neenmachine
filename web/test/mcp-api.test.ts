import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { expect, test } from 'bun:test'
import { createElement } from 'react'
import { renderToString } from 'react-dom/server'
import { definitions, grantable, type Server, useMcp } from '../src/pages/mcpApi'

const at = '2026-12-30T10:00:00.000000Z'
const row = (id: number, extra: object = {}) => ({ id, at, client_id: 'c'.repeat(32), server: 'exa', tool: 'web_search_exa', class: 'read', outcome: 'ok', ms: 812, bytes_in: 1, bytes_out: 2, ...extra })

// The calls query as the page builds it: render the hook once (it registers its queries), then run the calls query.
async function loadCalls(body: unknown) {
  globalThis.fetch = (async (path: string) => Response.json(path.includes('/calls') ? body : { servers: {}, clients: [] })) as typeof fetch
  const client = new QueryClient()
  try {
    renderToString(createElement(QueryClientProvider, { client }, createElement(() => { useMcp(); return null })))
    const query = client.getQueryCache().find({ queryKey: ['mcp', 'calls'] })!
    return await query.fetch()
  } finally {
    client.clear()
  }
}

test('an unknown-tool call and one unreadable row never hide the other audit rows', async () => {
  // The service writes class "unknown" for a tool the catalog does not hold (gateway.py).
  const unknown = row(2, { server: 'nope', tool: 'nope__x', class: 'unknown', outcome: 'unknown_tool', ms: 0 })
  const result = await loadCalls({ calls: [row(3), unknown, { id: 1, at: 'not a time' }] })
  expect(result).toEqual({ calls: [row(3), unknown], skipped: 1 })
})

test('grants offer server definitions only and drop names the gateway refuses', () => {
  // The servers reply after a definition expands per connected account (gateway.py `states`).
  const server = (definition: string | undefined, valid = true): Server => ({ valid, state: valid ? 'ready' : 'invalid', tools: 1, definition })
  const names = definitions({ exa: server('exa'), linear_acme: server('linear'), linear_beta: server('linear'), broken: server(undefined, false) })
  expect(names).toEqual(['exa', 'linear'])
  expect(grantable({ '*': 'read', linear: 'write', linear_acme: 'read' }, names)).toEqual({ kept: { '*': 'read', linear: 'write' }, dropped: ['linear_acme'] })
})
