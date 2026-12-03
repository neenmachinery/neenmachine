import { expect, test } from 'bun:test'
import { readJson } from '../src/api'

const hasServices = (body: any) => Array.isArray(body?.services)
const json = (body: string, status = 200) => new Response(body, { status, headers: { 'Content-Type': 'application/json' } })

test('readJson rejects responses the page cannot render', async () => {
  const refused = await readJson(json('{}', 422), hasServices).catch((error) => error)
  expect(refused).toMatchObject({ status: 422, message: 'the request contains invalid information (422). check it and try again.' })
  const { routeErrorMessage } = await import('../src/api')
  expect(routeErrorMessage(refused)).toBe('the request contains invalid information (422). check it and try again.')
  expect(routeErrorMessage(new TypeError('Failed to fetch'))).toBe('cannot reach this service. check the connection, then retry.')
  expect(routeErrorMessage(new TypeError('bad render'))).toBe('this page hit an unexpected error. retry, or return later.')
  await expect(readJson(json('{}', 502), hasServices)).rejects.toThrow()
  await expect(readJson(new Response('<!doctype html>', { headers: { 'Content-Type': 'text/html' } }), hasServices)).rejects.toThrow()
  await expect(readJson(json('{}'), hasServices)).rejects.toThrow('unexpected response')
  await expect(readJson(json('{"services":null}'), hasServices)).rejects.toThrow('unexpected response')
  expect(await readJson(json('{"services":[]}'), hasServices)).toEqual({ services: [] })
})
