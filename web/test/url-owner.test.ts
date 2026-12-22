import { expect, test } from 'bun:test'
import { readdir, readFile } from 'node:fs/promises'

// src/urlParams.ts is the one writer of URL params. Anything else that writes history or params directly fails here.
const owner = 'src/urlParams.ts'
const fix = `writes URL params outside ${owner}. use setUrlParams(changes, { push }) or useUrlSearch() to write, ` +
  'useUrlParams() to read, useUrlHref() for a link to this page with changed params.'
const patterns = [
  /\buseSearchParams\b/g,
  /\bhistory\s*\.\s*(?:pushState|replaceState)\b/g,
  /\blocation\s*\.\s*(?:search|href|hash)\s*\+?=(?!=)/g,
  /\blocation\s*\.\s*replace\s*\(/g,
  /\bnavigation\s*\.\s*(?:navigate|reload)\b/g,
  /\b(?:window|document|globalThis)\s*\.\s*location\s*=(?!=)/g,
  // navigate('?…'), navigate('./?…'), navigate(`${pathname}?…`), <Link to="?…">: a target built on this page's URL.
  /\b(?:navigate\s*\(|to=\{?)\s*[`'"](?:(?:\.\/?)?\?|\$\{(?:(?:window\.)?location\.)?pathname\})/g,
  // navigate(pathname + '?…'): the same, concatenated.
  /\b(?:navigate\s*\(|to=\{)\s*(?:(?:window\.)?location\.)?pathname\s*\+\s*[`'"]\?/g,
  // navigate('/x' + location.search): a non-template target that carries this page's search.
  /\b(?:navigate\s*\(|to=\{)(?!\s*`)[^;)}\n]*\b(?:location\.search|searchParams)\b/g,
  // navigate(`/x/${id}${location.search}`), to={`/x/${id}${searchParams}`}: a direct template target carrying search.
  /\b(?:navigate\s*\(|to=\{)\s*`(?:\\.|[^`\\])*\b(?:location\.search|searchParams)\b/g,
  // navigate({ search }), to={{ search: … }}: an object target with a search, over any number of lines.
  /\b(?:navigate\s*\(|to=\{)\s*\{[^}]*\bsearch\b\s*[:,}]/g,
]

const controlKeywords = new Set(['if', 'while', 'for', 'with', 'switch', 'catch'])

function findEnclosingDelimiter(code: string, target: number) {
  const stack: { ch: '(' | '{' | '['; pos: number }[] = []
  let i = 0
  while (i < target) {
    const ch = code[i]
    if (ch === "'" || ch === '"' || ch === '`') {
      i++
      while (i < target && code[i] !== ch) {
        if (code[i] === '\\') i++
        i++
      }
      i++
      continue
    }
    if (ch === '(' || ch === '{' || ch === '[') stack.push({ ch, pos: i })
    else if (ch === ')' || ch === '}' || ch === ']') stack.pop()
    i++
  }
  return stack.at(-1) ?? null
}

function findMatchingClose(code: string, openPos: number): number {
  const open = code[openPos]
  const close = open === '(' ? ')' : open === '{' ? '}' : ']'
  let depth = 0
  let i = openPos
  while (i < code.length) {
    const ch = code[i]
    if (ch === "'" || ch === '"' || ch === '`') {
      i++
      while (i < code.length && code[i] !== ch) {
        if (code[i] === '\\') i++
        i++
      }
      i++
      continue
    }
    if (ch === open) depth++
    else if (ch === close) {
      depth--
      if (depth === 0) return i
    }
    i++
  }
  return -1
}

function isBareLocationAssignment(code: string, index: number): boolean {
  const before = code.slice(0, index).trimEnd()
  if (before.endsWith('.')) return false
  if (/\b(?:const|let|var|public|private|protected|readonly|static|declare|override)$/.test(before)) return false
  const stmtStart = Math.max(before.lastIndexOf(';'), before.lastIndexOf('\n'), before.lastIndexOf('{'), before.lastIndexOf('}')) + 1
  if (/^\s*(?:export\s+)?(?:const|let|var)\b/.test(before.slice(stmtStart))) return false

  const enclosing = findEnclosingDelimiter(code, index)
  if (!enclosing) return true

  const closePos = findMatchingClose(code, enclosing.pos)
  const afterClose = closePos >= 0 ? code.slice(closePos + 1).trimStart() : ''
  const beforeOpen = code.slice(0, enclosing.pos).trimEnd()

  if (enclosing.ch === '(') {
    const tokenBefore = beforeOpen.match(/([A-Za-z_$][\w$]*)$/)?.[1]
    if (tokenBefore && controlKeywords.has(tokenBefore)) return true
    if (afterClose.startsWith('=>') || afterClose.startsWith('{')) return false
    if (afterClose.startsWith(':') && !beforeOpen.endsWith('?')) return false
    return true
  }

  const hasDestructuringSuffix = /^(?:=(?!=)|,|[:)\]}]|(?:of|in)\b)/.test(afterClose)
  const hasDestructuringPrefix = /(?:\b(?:const|let|var)|[([,:])$/.test(beforeOpen)
  if (enclosing.ch === '{') return !(hasDestructuringPrefix && hasDestructuringSuffix)
  if (enclosing.ch === '[') return !(hasDestructuringSuffix && (hasDestructuringPrefix || afterClose.startsWith('=')))

  return true
}

// Comments become spaces (lines kept, for line numbers); strings and template literals stay as they are.
const stripComments = (source: string) => source.replace(/("(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`)|\/\/[^\n]*|\/\*[\s\S]*?\*\//g,
  (match, literal) => literal ?? match.replace(/[^\n]/g, ' '))

export function urlWrites(source: string, file: string) {
  const code = stripComments(source)
  const format = (index: number, text: string) =>
    `${file}:${code.slice(0, index).split('\n').length}: ${fix} (${text.replace(/\s+/g, ' ')})`
  const hits = patterns.flatMap((pattern) => [...code.matchAll(pattern)].map((match) => format(match.index, match[0])))
  for (const match of code.matchAll(/\blocation\s*=(?!=)/g)) {
    if (isBareLocationAssignment(code, match.index)) hits.push(format(match.index, match[0]))
  }
  return hits
}

test('only src/urlParams.ts writes URL params', async () => {
  const files = (await readdir(new URL('../src/', import.meta.url), { recursive: true }))
    .filter((name) => /\.tsx?$/.test(name) && `src/${name}` !== owner)
  const found = (await Promise.all(files.map(async (name) => urlWrites(await readFile(new URL(`../src/${name}`, import.meta.url), 'utf8'), `src/${name}`)))).flat()
  expect(found.join('\n')).toBe('')
})

test.each([
  ['const [params, setParams] = useSearchParams()'],
  ['history.pushState(null, "", "?q=a")'],
  ['window.history . replaceState(state, "")'],
  ['location.search = "?q=a"'],
  ['window.location.href = next'],
  ['location.hash = "#x"'],
  ['location.replace(url)'],
  ['navigation.navigate(url)'],
  ['navigation.reload()'],
  ['navigate("?q=a")'],
  ["navigate(`${pathname}?${params}`)"],
  ['<Link to="?id=3">'],
  ['<Link to={`${location.pathname}?q=${q}`}>'],
  ['navigate({ search })'],
  ['navigate({ search: "?q=a" })'],
  ['<Link to={{ pathname, search }}>'],
  ['navigate({\n  pathname,\n  search: next,\n})'],
  ["navigate(location.pathname + '?q=a')"],
  ['navigate(pathname + `?q=${q}`)'],
  ["navigate('/tasks' + location.search)"],
  ['navigate(`/tasks${location.search}`)'],
  ['navigate(`/x/${id}${location.search}`)'],
  ['<Link to={`/x/${id}${location.search}`}>'],
  ['navigate(`/x?kind=${kind}&${searchParams.toString()}`)'],
  ['<Link to={`/x?${searchParams.toString()}`}>'],
  ['navigate (`${pathname}?q`)'],
  ["window.location = '?q=a'"],
  ['document.location = url'],
  ["globalThis.location = '?q=a'"],
  ['window.location.href = "?q=a"'],
  ['location.search += "&q=a"'],
  ["navigate('.?q=a')"],
  ["navigate('./?q=a')"],
  ['navigate(`${window.location.pathname}?q=a`)'],
  ["location = '?q=a'"],
  ["onClick(() => { location = '?q=a' })"],
])('catches %j', (source) => {
  expect(urlWrites(source, 'src/x.ts')).toHaveLength(1)
})

test.each([
  ['navigate(folderUrl(id))'],
  ['navigate(-1)'],
  ['`${url.pathname}?${params}` === here'],
  ['location.assign(to)'],
  ['if (location.search === "?q=a") go()'],
  ['const navigation = useNavigation(); navigation.state'],
  ['<Link to="/tasks?view=docs">'],
  ['// navigate("?q=a") in a comment'],
  ['/* history.pushState() */ const ok = 1'],
  ['const url = "https://x.invalid/a"; navigate(url)'],
  ["navigate(pathname + '/edit')"],
  ['if (window.location === here) go()'],
  ['const location = useLocation()'],
  ['function f(location = fallback) {}'],
  ['const { location = fallback } = value'],
  ['const f = (location = fallback) => location'],
  ['function f({ location = fallback }: Props) {}'],
  ['<Link to={href}>x</Link>\nconst x = searchParams.get("q")'],
  ['<Link to={href}>{searchParams.get("q")}</Link>'],
  ['<Link to={`/x/${id}`}>{searchParams.get("q")}</Link>'],
])('ignores %j', (source) => {
  expect(urlWrites(source, 'src/x.ts')).toEqual([])
})

test('names the file, line and fix', () => {
  expect(urlWrites('const a = 1\n// useSearchParams\nconst [p] = useSearchParams()', 'src/x.ts'))
    .toEqual([`src/x.ts:3: ${fix} (useSearchParams)`])
})
