// Only the surface owner announces problems on agent surfaces: every other agent file reports to it, so a surface never
// has two alerts or two retries (NM-309).
import { expect, test } from 'bun:test'
import { readdirSync, readFileSync } from 'node:fs'
import { join, relative } from 'node:path'
import { parseAst } from 'rolldown/parseAst'

const src = join(import.meta.dir, '../src')
const owner = 'src/pages/agentOutage.tsx'
const agentFile = /^(Agent|agent|Main|useMainThread|usePendingStatus|useTranscriptDisclosures|useOwned|hostEvent)[^/]*\.tsx?$/
// An alert role in any form (`role="alert"`, `role={x ? 'alert' : …}`), an assertive live region, or an Alert component.
const alert = /(["'`])alert\1|aria-live=\{?["'`]assertive|<Alert[\s/>]/

const files = (dir: string): string[] => readdirSync(dir, { withFileTypes: true }).flatMap((entry) =>
  entry.isDirectory() ? files(join(dir, entry.name)) : agentFile.test(entry.name) ? [join(dir, entry.name)] : [])

test('agent files leave alerts to the surface owner', () => {
  const found = files(src).filter((path) => relative(join(src, '..'), path) !== owner).flatMap((path) =>
    readFileSync(path, 'utf8').split('\n').flatMap((line, index) => alert.test(line)
      ? [`${relative(join(src, '..'), path)}:${index + 1}: only the surface owner renders an alert. register it through useOwnedRead or useOwnedValue (a failed read, with its GET retry) or useOwnedWrite (a write's outcome) from ${owner}; the surface's SurfaceAlert shows it. keep text next to a control plain, tied with aria-describedby.`]
      : []))
  expect(found).toEqual([])
})

test('the owner is the one place with an alert', () => {
  expect(alert.test(readFileSync(join(src, '..', owner), 'utf8'))).toBe(true)
})

// Every agent data read and write runs through an owned helper of the owner, which registers its own failure and its
// own GET retry: a read or write that calls the api layer itself is a failure nobody reports, or a retry that reads
// something else again (review-589-r7 findings 1 and 2).
const apiFiles = ['src/pages/agentApi.ts', 'src/pages/agentMainApi.ts', 'src/api.ts'].map((path) => join(src, '..', path))
// The /agent route loader warms the accounts read; the dialog's owned read claims it (holdAccounts) and reports it.
const exempt = new Set([owner, 'src/pages/agentLoader.ts', 'src/pages/agentApi.ts', 'src/pages/agentMainApi.ts'])
const helpers = /^useOwned[A-Z]/
// Api exports that make no request: text and status helpers, refusal classes, and the accounts claim (its `read` runs
// in an owned read).
const pure = new Set(['plainPreview', 'blockKind', 'holdAccounts'])
type Node = { type: string; [key: string]: any }
// The api layer's exported functions, less those that make no request.
const requests = new Set(apiFiles.flatMap((file) => (parseAst(readFileSync(file, 'utf8'), { lang: 'ts' }) as unknown as Node).body
  .filter((node: Node) => node.type === 'ExportNamedDeclaration' && node.declaration).flatMap(({ declaration }: Node) =>
    declaration.type === 'FunctionDeclaration' ? [declaration.id.name]
    : declaration.type === 'VariableDeclaration' ? declaration.declarations.filter((item: Node) => /Function/.test(item.init?.type)).map((item: Node) => item.id.name)
    : [])).filter((name: string) => !pure.has(name)))
const resolveImport = (from: string, spec: string) => [`${join(from, '..', spec)}.ts`, `${join(from, '..', spec)}.tsx`, join(from, '..', spec)]

function apiCalls(path: string, text: string) {
  const ast = parseAst(text, { lang: path.endsWith('x') ? 'tsx' : 'ts' }) as unknown as Node
  const api = new Set<string>()
  const owned = new Set<string>()
  const found: string[] = []
  const line = (at: number) => text.slice(0, at).split('\n').length
  const ownedCall = (node: Node) => node.type === 'CallExpression' && (
    (node.callee.type === 'Identifier' && helpers.test(node.callee.name))
    || (node.callee.type === 'Identifier' && owned.has(node.callee.name))
    || (node.callee.type === 'MemberExpression' && node.callee.object.type === 'Identifier' && owned.has(node.callee.object.name)))
  const walk = (node: Node, inside: boolean) => {
    if (!node || typeof node.type !== 'string') return
    if (node.type === 'ImportDeclaration' && node.importKind !== 'type'
      && resolveImport(path, node.source.value).some((file) => apiFiles.includes(file))) {
      for (const spec of node.specifiers) if (spec.importKind !== 'type' && requests.has(spec.imported?.name)) api.add(spec.local.name)
    }
    if (node.type === 'VariableDeclarator' && ((node.init?.type === 'CallExpression' && node.init.callee.type === 'Identifier'
      && helpers.test(node.init.callee.name)) || (node.init?.type === 'Identifier' && owned.has(node.init.name)))) {
      if (node.id.type === 'Identifier') owned.add(node.id.name)
      else if (node.id.type === 'ObjectPattern') for (const prop of node.id.properties) if (prop.value?.type === 'Identifier') owned.add(prop.value.name)
    }
    // Any use of a request function (a call, or passing it on), not only a call by name.
    if (node.type === 'Identifier' && !inside && (api.has(node.name) || node.name === 'fetch')) found.push(`${relative(join(src, '..'), path)}:${line(node.start)}: ${node.name} outside an owned helper. run a read through useOwnedRead or useOwnedValue (its own failure and GET retry), and a write through useOwnedWrite's run, from ${owner}.`)
    for (const [key, value] of Object.entries(node)) {
      if (key === 'type' || !value || typeof value !== 'object') continue
      // Names that are not a use: an import, a property key, a member name.
      if (node.type === 'ImportDeclaration' || ((node.type === 'Property' || node.type === 'MemberExpression') && !node.computed && (key === 'key' || key === 'property'))) continue
      const into = inside || (ownedCall(node) && key === 'arguments')
      if (Array.isArray(value)) for (const child of value) walk(child, into)
      else walk(value as Node, into)
    }
  }
  // Imports and owned names first, so a use above its declaration in the file still counts.
  const declare = (node: Node) => {
    if (!node || typeof node.type !== 'string') return
    if (node.type === 'ImportDeclaration' || node.type === 'VariableDeclarator') walk({ type: 'Scan', node: { ...node, init: node.init && { ...node.init, arguments: [] } } } as Node, true)
    for (const value of Object.values(node)) if (value && typeof value === 'object') (Array.isArray(value) ? value : [value]).forEach(declare)
  }
  declare(ast)
  walk(ast, false)
  return found
}

test('agent reads and writes go through the owned helpers', () => {
  const found = files(src).filter((path) => !exempt.has(relative(join(src, '..'), path)))
    .flatMap((path) => apiCalls(path, readFileSync(path, 'utf8')))
  expect(found).toEqual([])
})

test('a composed owned helper is built on the owner', () => {
  const found = files(src).filter((path) => relative(join(src, '..'), path) !== owner).flatMap((path) => {
    const text = readFileSync(path, 'utf8')
    return [...text.matchAll(/export function (useOwned[A-Za-z]*)/g)].filter(() => !/\buseOwned(Read|Value|Write)(<[^()]*>)?\(/.test(text))
      .map(([, name]) => `${relative(join(src, '..'), path)}: ${name} must run its reads and writes through useOwnedRead, useOwnedValue, or useOwnedWrite from ${owner}.`)
  })
  expect(found).toEqual([])
})
