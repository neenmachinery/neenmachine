import { expect, test } from 'bun:test'
import { readdir, readFile } from 'node:fs/promises'

// bun runs every test file in one process, so a DOM global one file replaces or deletes and does not put back exactly
// breaks a later file (NM-203: the board export failed after one-press deleted document, and after press-window left a
// window with no location). test/globals.ts is the one owner of those writes.
const fix = 'use replaceGlobals (in a test) or useGlobals (for a file) from test/globals.ts, which restore the exact descriptor'
const name = '(?:window|document|navigator|location)'
const rules: [RegExp, string][] = [
  [new RegExp(`\\bglobalThis\\b[^=\\n]*?[.'"]${name}['"\\]]*\\s*=(?![=>])|^\\s*${name}\\s*=(?![=>])`), 'assigns'],
  [new RegExp(`\\b(?:delete|Reflect\\.deleteProperty|Reflect\\.set|Object\\.defineProperty|Object\\.assign)\\b[^\\n]*\\bglobalThis\\b[^\\n]*\\b${name}\\b`), 'replaces or deletes'],
]

test('no test file but test/globals.ts writes window, document, navigator or location', async () => {
  const tests = new URL('./', import.meta.url)
  const violations: string[] = []
  for (const file of (await readdir(tests, { recursive: true })).filter(file => /\.tsx?$/.test(file) && !['globals.ts', 'globals-owner.test.ts'].includes(file))) {
    const lines = (await readFile(new URL(file, tests), 'utf8')).split('\n')
    lines.forEach((line, index) => {
      for (const [rule, what] of rules) if (rule.test(line)) violations.push(`test/${file}:${index + 1} ${what} a DOM global: ${fix}`)
    })
  }
  expect(violations).toEqual([])
})

// mock.module replaces a module for the whole bun process and is never undone, so every later file that imports it gets the
// stub (round 1 of NM-152 mocked tasksPanels this way).
test('no collected test file calls mock.module', async () => {
  const tests = new URL('./', import.meta.url)
  const violations: string[] = []
  for (const file of (await readdir(tests, { recursive: true })).filter(file => /[._](?:test|spec)\.[jt]sx?$/.test(file) && file !== 'globals-owner.test.ts')) {
    const lines = (await readFile(new URL(file, tests), 'utf8')).split('\n')
    lines.forEach((line, index) => {
      if (/\bmock\.module\(/.test(line)) violations.push(`test/${file}:${index + 1} calls mock.module, which leaks into every later test file: run such a test in a spawned process (Bun.spawnSync([process.execPath, 'test', <non-.test path>]))`)
    })
  }
  expect(violations).toEqual([])
})
