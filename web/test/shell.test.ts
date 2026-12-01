import { expect, test } from 'bun:test'
import { spawnSync } from 'node:child_process'
import { shellQuote } from '../src/pages/artifacts'

test('shellQuote makes any filename one inert shell word', () => {
  expect(shellQuote("a'b")).toBe(`'a'\\''b'`)
  for (const name of ["a'b; rm -rf ~", '$(touch pwned)`id`', "'", '', 'x\ny', '-o', 'résumé *.pdf']) {
    const out = spawnSync('sh', ['-c', `printf %s ${shellQuote(name)}`], { encoding: 'utf8' })
    expect(out.stdout).toBe(name)
  }
})
