import { expect, test } from 'bun:test'
import { execFileSync } from 'node:child_process'
import { readdir, readFile } from 'node:fs/promises'
import { fileURLToPath } from 'node:url'

const checker = fileURLToPath(new URL('./url-owner-check.mjs', import.meta.url))
const fix = 'writes URL params outside src/urlParams.ts. use setUrlParams(changes, { push }) or useUrlSearch() to write, ' +
  'useUrlParams() to read, useUrlHref() for a link to this page with changed params.'

function scan(input: { source: string; file: string }[]): string[] {
  return JSON.parse(execFileSync('node', [checker], { input: JSON.stringify(input), encoding: 'utf8', timeout: 10_000 }))
}

export function urlWrites(source: string, file: string): string[] {
  return scan([{ source, file }])
}

test('only src/urlParams.ts writes URL params', async () => {
  const root = new URL('../src/', import.meta.url)
  const files = (await readdir(root, { recursive: true })).filter((name) => /\.tsx?$/.test(name))
  const input = await Promise.all(files.map(async (name) => ({
    source: await readFile(new URL(name, root), 'utf8'), file: `src/${name}`,
  })))
  expect(scan(input).join('\n')).toBe('')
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
  ['<Link to="?id=3" />'],
  ['<Link to={`${location.pathname}?q=${q}`} />'],
  ['navigate({ search })'],
  ['navigate({ search: "?q=a" })'],
  ['<Link to={{ pathname, search }} />'],
  ['navigate({\n  pathname,\n  search: next,\n})'],
  ["navigate(location.pathname + '?q=a')"],
  ['navigate(pathname + `?q=${q}`)'],
  ["navigate('/tasks' + location.search)"],
  ['navigate(`/tasks${location.search}`)'],
  ['navigate(`/x/${id}${location.search}`)'],
  ['navigate(`/x/${`${location.search}`}`)'],
  ['<Link to={`/x/${`${location.search}`}`} />'],
  ['<Link to={`/x/${id}${location.search}`} />'],
  ['navigate(`/x?kind=${kind}&${searchParams.toString()}`)'],
  ['<Link to={`/x?${searchParams.toString()}`} />'],
  ["navigate(`/x${ok ? location.search : ''}`)"],
  ["<Link to={`/x${ok ? searchParams.toString() : ''}`} />"],
  ["navigate('/x' + (ok ? location.search : ''))"],
  ["navigate(`/x${location.search || ''}`)"],
  ['navigate(`/x${ok && location.search}`)'],
  ["navigate(`/x${suffix ?? (ok ? '' : location.search)}`)"],
  ['navigate (`${pathname}?q`)'],
  ["window.location = '?q=a'"],
  ['document.location = url'],
  // Keep the synthetic assignment off a single source line for globals-owner.test.ts.
  ['globalThis.' +
    "location = '?q=a'"],
  ['window.location.href = "?q=a"'],
  ['location.search += "&q=a"'],
  ["navigate('.?q=a')"],
  ["navigate('./?q=a')"],
  ['navigate(`${window.location.pathname}?q=a`)'],
  ["location = '?q=a'"],
  ["onClick(() => { location = '?q=a' })"],
  ['const x = `${`${(location = fallback)}`}`'],
  ['function f(value = (location.href = next)) {}'],
])('catches %j', (source) => {
  expect(urlWrites(source, 'src/x.tsx')).toHaveLength(1)
})

test.each([
  ['navigate(folderUrl(id))'],
  ['navigate(-1)'],
  ['`${url.pathname}?${params}` === here'],
  ['location.assign(to)'],
  ['if (location.search === "?q=a") go()'],
  ['const navigation = useNavigation(); navigation.state'],
  ['<Link to="/tasks?view=docs" />'],
  ['// navigate("?q=a") in a comment'],
  ['/* history.pushState() */ const ok = 1'],
  ['const url = "https://x.invalid/a"; navigate(url)'],
  ["navigate(pathname + '/edit')"],
  ['if (window.location === here) go()'],
  ['const location = useLocation()'],
  ['class X { location = fallback }'],
  ['const x = `${((location = fallback) => location)()}`'],
  ['const x = `${(({ location = fallback }) => location)({})}`'],
  ['function f(location: Location) { location = fallback; location.href = next }'],
  ['function f(window: Window) { window.location.href = next; window.history.pushState(state, "") }'],
  ['const example = `history.pushState(state, "") and location.search = next`'],
  ['navigate(`/x/${`location.search`}`)'],
  ['navigate(href, { state: location.search }); const x = searchParams.get("q")'],
  ['const change = history.pushState; const reload = navigation.reload'],
  ['function f(location = fallback) {}'],
  ['const { location = fallback } = value'],
  ['const f = (location = fallback) => location'],
  ['function f({ location = fallback }: Props) {}'],
  ['<Link to={href}>x</Link>\nconst x = searchParams.get("q")'],
  ['<Link to={href}>{searchParams.get("q")}</Link>'],
  ['<Link to={`/x/${id}`}>{searchParams.get("q")}</Link>'],
  ["navigate(`/x${location.search ? '/yes' : '/no'}`)"],
  ["navigate(`/x${ok ? format(() => location.search) : ''}`)"],
  ["<Link to={`/x${suffix || ''}`}>{location.search}</Link>"],
])('ignores %j', (source) => {
  expect(urlWrites(source, 'src/x.tsx')).toEqual([])
})

test('allows the owner to write', () => {
  expect(urlWrites('location.search = next', 'src/urlParams.ts')).toEqual([])
})

test('names the file, line and fix', () => {
  expect(urlWrites('const a = 1\n// useSearchParams\nconst [p] = useSearchParams()', 'src/x.ts'))
    .toEqual([`src/x.ts:3: ${fix} (useSearchParams)`])
})
