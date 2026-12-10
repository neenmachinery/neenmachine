import { afterAll, beforeAll } from 'bun:test'

// The one owner of replaced globals (window, document, navigator, location, ...) in tests. bun runs every test file in
// one process, so a global a file replaces must go back exactly as it was, or a later file sees it (NM-203).
// test/globals-owner.test.ts fails on any other write of window, document, navigator or location.

// Replaces each global and returns the restore, which puts back the exact descriptor (or deletes one that was absent).
export function replaceGlobals(values: Record<string, unknown>): () => void {
  const saved = Object.keys(values).map(name => [name, Object.getOwnPropertyDescriptor(globalThis, name)] as const)
  for (const [name, value] of Object.entries(values)) Object.defineProperty(globalThis, name, { configurable: true, enumerable: true, writable: true, value })
  return () => {
    for (const [name, descriptor] of saved) {
      if (descriptor) Object.defineProperty(globalThis, name, descriptor)
      else Reflect.deleteProperty(globalThis, name)
    }
  }
}

// For a whole file: replaced before its first test and restored after its last. bun runs neither hook for a file with
// no test that matches `-t`, so a filtered run leaves the globals alone (a replacement at import would leak).
export function useGlobals(values: Record<string, unknown>): void {
  let restore = () => {}
  beforeAll(() => { restore = replaceGlobals(values) })
  afterAll(() => restore())
}
