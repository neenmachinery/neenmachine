import assert from 'node:assert/strict'
import { test } from 'node:test'
import { artifactNavigationURL } from './artifact-navigation.mjs'

const origin = new URL('https://gate.example')

test('artifacts browser navigation returns a canonical same-origin string', () => {
  const href = artifactNavigationURL('/./artifacts?folder=child', origin)
  assert.equal(typeof href, 'string')
  assert.equal(href, `${origin.origin}/artifacts?folder=child`)
})

test('artifacts browser navigation rejects unsafe or out-of-scope destinations', () => {
  for (const ref of [
    'https://other.example/artifacts', 'https://user:pass@gate.example/artifacts',
    '/artifacts#', '/artifacts#viewer', '//gate.example/artifacts',
    '/folder/../artifacts', '/%2e/artifacts', '/artifacts\\', '/artifacts/api/files',
    new URL('/artifacts', origin),
  ]) {
    assert.throws(() => artifactNavigationURL(ref, origin), { code: 'ERR_ASSERTION' }, String(ref))
  }
  assert.throws(() => artifactNavigationURL('/artifacts', 'https://user@gate.example'), { code: 'ERR_ASSERTION' })
})
