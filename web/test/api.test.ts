import { expect, test } from 'bun:test'
import { readJson } from '../src/api'

const hasServices = (body: any) => Array.isArray(body?.services)
const json = (body: string, status = 200) => new Response(body, { status, headers: { 'Content-Type': 'application/json' } })

test('readJson rejects responses the page cannot render', async () => {
  await expect(readJson(json('{}', 502), hasServices)).rejects.toThrow()
  await expect(readJson(new Response('<!doctype html>', { headers: { 'Content-Type': 'text/html' } }), hasServices)).rejects.toThrow()
  await expect(readJson(json('{}'), hasServices)).rejects.toThrow('unexpected response')
  await expect(readJson(json('{"services":null}'), hasServices)).rejects.toThrow('unexpected response')
  expect(await readJson(json('{"services":[]}'), hasServices)).toEqual({ services: [] })
})
