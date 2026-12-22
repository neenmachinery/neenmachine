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
  /\b(?:window|document)\s*\.\s*location\s*=(?!=)/g,
  /(?<!\b(?:const|let|var)\s+)(?<!\.\s*)\blocation\s*=(?!=)/g,
  // navigate('?…'), navigate('./?…'), navigate(`${pathname}?…`), <Link to="?…">: a target built on this page's URL.
  /\b(?:navigate\s*\(|to=\{?)\s*[`'"](?:(?:\.\/?)?\?|\$\{(?:(?:window\.)?location\.)?pathname\})/g,
  // navigate(pathname + '?…'): the same, concatenated.
  /\b(?:navigate\s*\(|to=\{)\s*(?:(?:window\.)?location\.)?pathname\s*\+\s*[`'"]\?/g,
  // navigate('/x' + location.search), to={`/x${searchParams}`}: a target that carries this page's search.
  /\b(?:navigate\s*\(|to=\{)[^;)}\n]*\b(?:location\.search|searchParams)\b/g,
  // navigate({ search }), to={{ search: … }}: an object target with a search, over any number of lines.
  /\b(?:navigate\s*\(|to=\{)\s*\{[^}]*\bsearch\b\s*[:,}]/g,
]

// Comments become spaces (lines kept, for line numbers); strings and template literals stay as they are.
const stripComments = (source: string) => source.replace(/("(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`)|\/\/[^\n]*|\/\*[\s\S]*?\*\//g,
  (match, literal) => literal ?? match.replace(/[^\n]/g, ' '))

export function urlWrites(source: string, file: string) {
  const code = stripComments(source)
  return patterns.flatMap((pattern) => [...code.matchAll(pattern)].map((match) =>
    `${file}:${code.slice(0, match.index).split('\n').length}: ${fix} (${match[0].replace(/\s+/g, ' ')})`))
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
  ['<Link to={`/x?${searchParams.toString()}`}>'],
  ['navigate (`${pathname}?q`)'],
  ["window.location = '?q=a'"],
  ['document.location = url'],
  ['window.location.href = "?q=a"'],
  ['location.search += "&q=a"'],
  ["navigate('.?q=a')"],
  ["navigate('./?q=a')"],
  ['navigate(`${window.location.pathname}?q=a`)'],
  ["location = '?q=a'"],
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
  ['<Link to={href}>x</Link>\nconst x = searchParams.get("q")'],
  ['<Link to={href}>{searchParams.get("q")}</Link>'],
])('ignores %j', (source) => {
  expect(urlWrites(source, 'src/x.ts')).toEqual([])
})

test('names the file, line and fix', () => {
  expect(urlWrites('const a = 1\n// useSearchParams\nconst [p] = useSearchParams()', 'src/x.ts'))
    .toEqual([`src/x.ts:3: ${fix} (useSearchParams)`])
})
