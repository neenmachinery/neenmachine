// Only the surface owner announces problems on agent surfaces: every other agent file reports to it, so a surface never
// has two alerts or two retries (NM-309).
import { expect, test } from 'bun:test'
import { readdirSync, readFileSync } from 'node:fs'
import { join, relative } from 'node:path'

const src = join(import.meta.dir, '../src')
const owner = 'src/pages/agentOutage.tsx'
const agentFile = /^(Agent|agent|Main|useMainThread|usePendingStatus|useTranscriptDisclosures|hostEvent)[^/]*\.tsx?$/
// An alert role in any form (`role="alert"`, `role={x ? 'alert' : …}`), an assertive live region, or an Alert component.
const alert = /(["'`])alert\1|aria-live=\{?["'`]assertive|<Alert[\s/>]/

const files = (dir: string): string[] => readdirSync(dir, { withFileTypes: true }).flatMap((entry) =>
  entry.isDirectory() ? files(join(dir, entry.name)) : agentFile.test(entry.name) ? [join(dir, entry.name)] : [])

test('agent files leave alerts to the surface owner', () => {
  const found = files(src).filter((path) => relative(join(src, '..'), path) !== owner).flatMap((path) =>
    readFileSync(path, 'utf8').split('\n').flatMap((line, index) => alert.test(line)
      ? [`${relative(join(src, '..'), path)}:${index + 1}: only the surface owner renders an alert. report it with useReadFailure (a failed read, with its GET retry) or useRefusal (a refused write or field) from ${owner}; the surface's SurfaceAlert shows it. keep text next to a control plain, tied with aria-describedby.`]
      : []))
  expect(found).toEqual([])
})

test('the owner is the one place with an alert', () => {
  expect(alert.test(readFileSync(join(src, '..', owner), 'utf8'))).toBe(true)
})
