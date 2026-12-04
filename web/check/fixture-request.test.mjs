import assert from 'node:assert/strict'
import { test } from 'node:test'
import { unhandledFixtureRequest } from './fixture-request.mjs'

test('fixture rejection logs the complete request target and active test step', ({ mock }) => {
  const log = mock.method(console, 'error', () => {})
  const lastListing = { folder: 'child', q: '', offset: 0, limit: 50 }
  const url = new URL('http://127.0.0.1:1234/artifacts/api/files?folder=&q=a%20b&q=c')
  const evidence = unhandledFixtureRequest('POST', url, { step: 'set input files', requests: [lastListing], uploads: 0 })
  assert.deepEqual(evidence, { method: 'POST', path: '/artifacts/api/files?folder=&q=a%20b&q=c', step: 'set input files', lastListing, posts: 0 })
  assert.deepEqual(log.mock.calls[0].arguments, ['unhandled fixture request', JSON.stringify(evidence)])
})
