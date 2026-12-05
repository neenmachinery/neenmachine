import { afterEach } from 'bun:test'

const realFetch = globalThis.fetch

afterEach(() => {
  globalThis.fetch = realFetch
})
