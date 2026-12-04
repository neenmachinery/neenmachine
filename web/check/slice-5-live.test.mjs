import assert from 'node:assert/strict'
import { execFile, execFileSync } from 'node:child_process'
import { once } from 'node:events'
import { createServer } from 'node:http'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { promisify } from 'node:util'

const web = fileURLToPath(new URL('../', import.meta.url))

test('live CLI requires exact checkout HEAD before contacting the origin', { timeout: 10000 }, async () => {
  const head = execFileSync('git', ['rev-parse', 'HEAD'], { cwd: web, encoding: 'utf8' }).trim()
  const mismatch = head.slice(0, -1) + (head.endsWith('0') ? '1' : '0')
  const requests = []
  const server = createServer((request, response) => {
    requests.push(`${request.method} ${request.url}`)
    // Stop after proving the checkout preflight reached the server revision read.
    response.writeHead(503).end()
  }).listen(0, '127.0.0.1')
  try {
    await once(server, 'listening', { signal: AbortSignal.timeout(2000) })
    const run = (revision) => promisify(execFile)(process.execPath, ['check/slice-5-live.mjs', 'live', revision], {
      cwd: web, timeout: 3000,
      env: { ...process.env, SLICE_5_ORIGIN: `http://127.0.0.1:${server.address().port}` },
    })
    await assert.rejects(run(head), { code: 1, stderr: 'GET: fixture returned HTTP 503\n' })
    assert.deepEqual(requests.splice(0), ['GET /api/services'])
    const error = await run(mismatch).catch((failure) => failure)
    assert.deepEqual(requests, [], 'a mismatched checkout must not contact the origin')
    assert.equal(error?.code, 1)
    assert.equal(error?.stderr, 'live requires checkout HEAD to match the expected revision\n')
  } finally {
    server.close()
  }
})
