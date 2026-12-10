import { expect, test } from 'bun:test'
import { readdir, readFile } from 'node:fs/promises'

// src/onePress.ts is the one owner of double-press timing. A second owner (a component that compares event times
// against its own window) drifts from it: the pages publish rows of check/list-more-focus.mjs broke that way.
const fix = 'use onePress.ts (actsOnOnePress on the button or its dialog, isSecondPress for a press outside a dialog)'
const rules: [RegExp, string][] = [
  [/\btimeStamp\b/, 'reads an event time'],
  [/\bdoublePress\b/, 'uses the double-press window'],
  [/\b(?:const|let|var)\s+\w*(?:[Dd]ouble|[Pp]ress|[Cc]lick)\w*\s*=\s*\d/, 'defines a press window'],
  // A press-sized number, or a named window (`gapMs`), whatever its name.
  [/(?:performance|Date)\.now\(\)\s*-[^\n]*[<>]=?\s*(?:\d{3}\b|[A-Za-z_$])/, 'compares a clock difference with a window'],
]

const sources = async () => (await readdir(new URL('../src/', import.meta.url), { recursive: true }))
  .filter(name => /\.tsx?$/.test(name) && name !== 'onePress.ts')

test('no file in src/ but onePress.ts times a press', async () => {
  const violations: string[] = []
  for (const name of await sources()) {
    const lines = (await readFile(new URL(`../src/${name}`, import.meta.url), 'utf8')).split('\n')
    lines.forEach((line, index) => {
      for (const [rule, what] of rules) if (rule.test(line)) violations.push(`src/${name}:${index + 1} ${what}: ${fix}`)
    })
  }
  expect(violations).toEqual([])
})

// Node cannot import src/onePress.ts, so a check that presses twice keeps a copy of the window, named as one.
test('a check copies the window only as a named mirror of onePress.ts', async () => {
  const checks = new URL('../check/', import.meta.url)
  const violations: string[] = []
  for (const name of (await readdir(checks)).filter(name => name.endsWith('.mjs'))) {
    const lines = (await readFile(new URL(name, checks), 'utf8')).split('\n')
    lines.forEach((line, index) => {
      if (rules[2][0].test(line) && !/^\/\/ Mirrors \w+ in src\/onePress\.ts/.test(lines[index - 1] ?? '')) {
        violations.push(`check/${name}:${index + 1} defines a press window: mirror doublePress from src/onePress.ts under a "// Mirrors doublePress in src/onePress.ts" comment`)
      }
    })
  }
  expect(violations).toEqual([])
})
