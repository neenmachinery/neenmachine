import { expect, test } from 'bun:test'
import type { LoaderFunctionArgs } from 'react-router'
import { loader } from '../src/pages/timeline'

test('timeline scaffold loader requests /timeline/healthz rather than /timeline/api/hello', async () => {
  const requested: Array<{ path: string; cache: RequestCache | undefined }> = []
  globalThis.fetch = (async (input: string | URL | Request, init?: RequestInit) => {
    const path = typeof input === 'string' ? input : input instanceof URL ? input.pathname : new URL(input.url).pathname
    requested.push({ path, cache: init?.cache })
    if (path === '/timeline/healthz') return Response.json({ status: 'ok' })
    return Response.json({ detail: 'Not Found' }, { status: 404 })
  }) as typeof fetch

  const args = {
    request: new Request('http://127.0.0.1/timeline'),
    params: {},
    context: {},
    unstable_pattern: '/timeline',
  } as LoaderFunctionArgs

  const data = await loader(args)
  expect(requested).toEqual([{ path: '/timeline/healthz', cache: 'no-store' }])
  expect(data).toEqual({ status: 'ok' })
})

test('timeline scaffold loader rejects malformed /timeline/healthz payloads', async () => {
  globalThis.fetch = (async () => Response.json({ status: 'degraded' })) as unknown as typeof fetch

  const args = {
    request: new Request('http://127.0.0.1/timeline'),
    params: {},
    context: {},
    unstable_pattern: '/timeline',
  } as LoaderFunctionArgs

  await expect(loader(args)).rejects.toThrow('unexpected response')
})
