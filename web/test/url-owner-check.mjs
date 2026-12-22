import { readFileSync } from 'node:fs'
import { API, SymbolFlags } from 'typescript/unstable/sync'
import { createVirtualFileSystem } from 'typescript/unstable/fs'
import * as ts from 'typescript/unstable/ast'

const { SyntaxKind: kind } = ts
const owner = 'src/urlParams.ts'
const fix = `writes URL params outside ${owner}. use setUrlParams(changes, { push }) or useUrlSearch() to write, ` +
  'useUrlParams() to read, useUrlHref() for a link to this page with changed params.'
const globalRoots = new Set(['window', 'document', 'globalThis', 'self'])
const locationFields = new Set(['search', 'href', 'hash'])
const methods = new Map([
  ['history', new Set(['pushState', 'replaceState'])],
  ['location', new Set(['replace'])],
  ['navigation', new Set(['navigate', 'reload'])],
])

const identifier = (node) => ts.isIdentifier(node) ? node.text : undefined
const literal = (node) => ts.isStringLiteralLikeNode(node) ? node.text : undefined
const member = (node) => {
  if (ts.isPropertyAccessExpression(node)) return node.name.text
  if (ts.isElementAccessExpression(node)) return literal(node.argumentExpression)
}
const targetBinaryOperators = new Set([kind.PlusToken, kind.AmpersandAmpersandToken, kind.BarBarToken, kind.QuestionQuestionToken])

// The parser identifies the pieces of a target; only these value-producing expressions
// are followed. Do not search arbitrary descendants (e.g. callback bodies or JSX children).
function* targetParts(expression) {
  const node = ts.skipOuterExpressions(expression)
  if (ts.isTemplateExpression(node)) {
    yield node.head.text
    for (const span of node.templateSpans) {
      yield* targetParts(span.expression)
      yield span.literal.text
    }
  } else if (ts.isConditionalExpression(node)) {
    yield* targetParts(node.whenTrue)
    yield* targetParts(node.whenFalse)
  } else if (ts.isBinaryExpression(node) && targetBinaryOperators.has(node.operatorToken.kind)) {
    yield* targetParts(node.left)
    yield* targetParts(node.right)
  } else {
    yield literal(node) ?? node
  }
}

function classify(sourceFile, checker, file) {
  // There are no DOM libs in this virtual project. Resolve local value bindings
  // before treating a browser name as global (including the special globalThis symbol).
  const isGlobal = (node, name) => identifier(node) === name &&
    !checker.resolveName(name, SymbolFlags.Value, node, true)

  function browserObject(expression, name) {
    const node = ts.skipOuterExpressions(expression)
    if (isGlobal(node, name)) return true
    if (member(node) !== name) return false
    const root = ts.skipOuterExpressions(node.expression)
    const rootName = identifier(root)
    return globalRoots.has(rootName) && isGlobal(root, rootName)
  }

  const locationMember = (node, name) => member(node) === name && browserObject(node.expression, 'location')
  const pathname = (node) => identifier(node) === 'pathname' || locationMember(node, 'pathname')
  const searchParams = (node) => identifier(node) === 'searchParams' || locationMember(node, 'searchParams')

  function inheritsSearch(part) {
    if (typeof part === 'string') return false
    if (locationMember(part, 'search') || searchParams(part)) return true
    if (!ts.isCallExpression(part)) return false
    const callee = ts.skipOuterExpressions(part.expression)
    return member(callee) === 'toString' && searchParams(ts.skipOuterExpressions(callee.expression))
  }

  function queryTarget(expression) {
    if (!expression) return false
    const node = ts.skipOuterExpressions(expression)
    if (ts.isObjectLiteralExpression(node)) return node.properties.some(hasSearchProperty)
    if (ts.isConditionalExpression(node)) return queryTarget(node.whenTrue) || queryTarget(node.whenFalse)
    const parts = [...targetParts(node)].filter((part) => part !== '')
    const [first, second] = parts
    if (typeof first === 'string' && /^(?:\.\/?)?\?/.test(first)) return true
    if (first && typeof first !== 'string' && pathname(first) && typeof second === 'string' && second.startsWith('?')) return true
    return parts.some(inheritsSearch)
  }

  function locationWrite(expression) {
    const target = ts.skipOuterExpressions(expression)
    return browserObject(target, 'location') ||
      (locationFields.has(member(target)) && browserObject(target.expression, 'location'))
  }

  function callSpan(node) {
    const callee = ts.skipOuterExpressions(node.expression)
    if (identifier(callee) === 'useSearchParams') return callee.end
    if (identifier(callee) === 'navigate' && queryTarget(node.arguments[0])) return node.end
    const method = member(callee)
    if (!method) return
    for (const [object, names] of methods) {
      if (names.has(method) && browserObject(callee.expression, object)) return callee.end
    }
  }

  function writeEnd(node) {
    if (ts.isBinaryExpression(node) && ts.isAssignmentOperator(node.operatorToken.kind) && locationWrite(node.left)) {
      return node.operatorToken.end
    }
    if (ts.isCallExpression(node)) return callSpan(node)
    if (ts.isImportSpecifier(node) && (node.propertyName ?? node.name).text === 'useSearchParams') {
      return (node.propertyName ?? node.name).end
    }
    if (ts.isJsxAttribute(node) && identifier(node.name) === 'to' && node.initializer) {
      const target = ts.isJsxExpression(node.initializer) ? node.initializer.expression : node.initializer
      if (queryTarget(target)) return node.end
    }
  }

  const hits = []
  function visit(node) {
    const end = writeEnd(node)
    if (end !== undefined) {
      const start = node.getStart(sourceFile)
      const { line } = sourceFile.getLineAndCharacterOfPosition(start)
      const text = sourceFile.text.slice(start, end).replace(/\s+/g, ' ')
      hits.push(`${file}:${line + 1}: ${fix} (${text})`)
    }
    node.forEachChild(visit)
  }
  visit(sourceFile)
  return hits
}

function hasSearchProperty(node) {
  if (!ts.isPropertyAssignment(node) && !ts.isShorthandPropertyAssignment(node)) return false
  const name = ts.isComputedPropertyName(node.name) ? literal(node.name.expression) : identifier(node.name) ?? literal(node.name)
  return name === 'search'
}

// TS 7's synchronous client uses Node's child-process pipes. Keep that runtime
// detail here. Parse only the supplied texts, without imports, lib files, or execution.
const input = JSON.parse(readFileSync(0, 'utf8')).filter(({ file }) => file !== owner)
if (input.length === 0) {
  console.log('[]')
} else {
  const files = input.map(({ file }, index) => `/url-owner/${index}${file.endsWith('.tsx') ? '.tsx' : '.ts'}`)
  const config = '/url-owner/tsconfig.json'
  const fs = createVirtualFileSystem({
    ...Object.fromEntries(input.map(({ source }, index) => [files[index], source])),
    [config]: JSON.stringify({ files, compilerOptions: {
      jsx: 'preserve', noLib: true, noResolve: true, types: [], moduleDetection: 'force',
    } }),
  })
  const api = new API({ fs: { ...fs, readFile: (path) => fs.readFile(path) ?? null } })
  try {
    const snapshot = api.updateSnapshot({ openProjects: [config] })
    try {
      const { program, checker } = snapshot.getProject(config)
      console.log(JSON.stringify(input.flatMap(({ file }, index) => classify(program.getSourceFile(files[index]), checker, file))))
    } finally {
      snapshot.dispose()
    }
  } finally {
    api.close()
  }
}
