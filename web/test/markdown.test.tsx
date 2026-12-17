import { expect, test } from 'bun:test'
import { renderToStaticMarkup } from 'react-dom/server'
import mermaidLib from 'mermaid'
import { mermaidConfig, renderTree } from '../src/Markdown'
import { previewTable, type Table } from '../src/csv'
import { type Hast, parseMarkdown } from '../src/markdownParse'
import { createTextWorker } from '../src/textWorker'

// The worker's pipeline called directly, then the page's components.
const html = (text: string, repo?: string) =>
  renderToStaticMarkup(<>{renderTree(parseMarkdown(text, { repo, event: 865 }), { itemUrl: 'https://linear.app/x/issue/PHO-1' })}</>)

// Compare the rendered tags and attributes without pinning presentation classes. Keep any
// class used by these assertions as a whole token, and check banned markup on the raw output.
const structure = (markup: string) => markup.replace(
  /(<(?:h[3-6]|table|th|td|blockquote|pre|code|details|summary|kbd|img|span|del|hr)\b[^>]*?) class="([^"]*)"/g,
  (_, tag: string, value: string) => {
    const hooks = value.split(/\s+/).filter(name => name === 'hljs' || name === 'image-fallback')
    if (tag === '<span' && !hooks.length) return `${tag} class="${value}"`
    return hooks.length ? `${tag} class="${hooks.join(' ')}"` : tag
  },
)

// [input, text that must not appear in the output]
const unsafe: [string, string][] = [
  ['[a](javascript:alert(1))', 'javascript:'],
  ['[a](JaVaScRiPt:alert(1))', 'alert(1)'],
  ['[a](data:text/html,<b>x</b>)', 'data:'],
  ['<a href="javascript:alert(1)">x</a>', 'javascript:'],
  ['<script>alert(1)</script>', '<script'],
  ['<iframe src="https://example.com"></iframe>', '<iframe'],
  ['<img src=x onerror=alert(1)>', 'onerror'],
  ['<div onclick="alert(1)">x</div>', 'onclick'],
  ['<a href="https://e.com" style="position:fixed">x</a>', 'style='],
  ['<style>body { display: none }</style>', '<style'],
  ['<svg onload="alert(1)"><circle r="1"/></svg>', '<svg'],
  ['<img src="javascript:alert(1)">', 'javascript:'],
  ['![x](data:image/svg+xml;base64,PHN2Zy8+)', 'data:'],
  ['<form action="https://e.com"><input name="q"></form>', '<form'],
  ['<p id="root">x</p>', 'id="root"'],
]

test.each(unsafe)('unsafe markup is inert: %s', (input, banned) => {
  expect(html(input, 'o/r').toLowerCase()).not.toContain(banned.toLowerCase())
})

test('an SVG renders only as an image source', () => {
  expect(structure(html('![logo](https://example.com/logo.svg)'))).toContain('<img src="https://example.com/logo.svg" alt="logo" loading="lazy"/>')
})

// One row per markdown row of the render audit: [name, input, expected substrings, absent substrings, repo].
const gfm: [string, string, string[], string[]?, string?][] = [
  ['headings sit under the panel title', '# a\n\n## b', ['<h3><span aria-hidden="true">## </span>a</h3>', '<h4><span aria-hidden="true">## </span>b</h4>']],
  ['html comments drop', 'a <!-- hidden --> b\n\n<!-- block -->', ['<p>a  b</p>'], ['hidden', 'block', '&lt;!--']],
  ['bullet list', '- a\n- b', ['<ul>\n<li>a</li>\n<li>b</li>\n</ul>']],
  ['nested lists keep their level', '1. one\n   1. one-a\n2. two\n   - deep\n     - deeper', ['<li>one\n<ol>\n<li>one-a</li>\n</ol>\n</li>', '<li>deep\n<ul>\n<li>deeper</li>']],
  ['ordered list start', '3. c\n4. d', ['<ol start="3">']],
  ['task list', '- [ ] open\n- [x] done', ['<input type="checkbox" disabled=""/> open', '<input type="checkbox" disabled="" checked=""/> done']],
  ['table', '| a | b |\n|:-|-:|\n| 1 | **2** |', ['<th style="text-align:left">a</th>', '<td style="text-align:right"><strong>2</strong></td>']],
  ['nested quote', '> a\n> > b', ['<blockquote>\n<p>a</p>\n<blockquote>\n<p>b</p>']],
  ['code fence is highlighted in the parse', '```python\ndef f(): pass\n```', ['<pre tabindex="0" aria-label="code block"><code class="hljs"><span class="hljs-keyword">def</span> <span class="hljs-title function_">f</span>(): <span class="hljs-keyword">pass</span></code></pre>']],
  ['code fence in an unknown language keeps its text', '```text\n<b>x</b>\n```', ['<pre tabindex="0" aria-label="code block"><code>&lt;b&gt;x&lt;/b&gt;</code></pre>']],
  ['mermaid fence shows its source until drawn', '```mermaid\nflowchart LR\n  A --> B\n```', ['flowchart LR\n  A --&gt; B']],
  ['details and summary', '<details><summary>more</summary>\n\nhidden **text**\n\n</details>', ['<details><summary>more</summary>', '<strong>text</strong>']],
  ['inline html', 'a<br>b H<sub>2</sub>O x<sup>2</sup> <kbd>K</kbd>', ['a<br/>b', '<sub>2</sub>', '<sup>2</sup>', '<kbd>K</kbd>']],
  ['picture', '<picture><source srcset="https://e.com/d.png"><img src="https://e.com/l.png" alt="p"></picture>', ['<picture><source srcSet="https://e.com/d.png"/><img src="https://e.com/l.png" alt="p" loading="lazy"/></picture>']],
  ['public image', '![cat](https://example.com/cat.png)', ['<img src="https://example.com/cat.png" alt="cat" loading="lazy"/>']],
  ['github attachment goes through the image proxy', '![s](https://github.com/user-attachments/assets/abc)',
    ['src="/activity/api/events/865/image?url=https%3A%2F%2Fgithub.com%2Fuser-attachments%2Fassets%2Fabc"']],
  ['linear upload goes through the image proxy', '![u](https://uploads.linear.app/a/b/c)', ['src="/activity/api/events/865/image?url=https%3A%2F%2Fuploads.linear.app%2Fa%2Fb%2Fc"']],
  ['relative image resolves against the repo', '![l](./docs/logo.png)', ['<img src="https://github.com/o/r/raw/HEAD/docs/logo.png"']],
  ['relative image without a repo is its alt text', '![l](docs/logo.png)', ['<span class="image-fallback">l</span>'], ['<img'], ''],
  ['angle-bracket link destination', '[trace](<https://e.com/a b>)', ['<a href="https://e.com/a%20b" target="_blank" rel="noreferrer noopener">trace</a>']],
  ['emoji shortcodes', ':rocket: :tada: :not_an_emoji:', ['🚀 🎉 :not_an_emoji:']],
  ['mention', 'ping @octo-cat, not a@b.com', ['<a href="https://github.com/octo-cat" target="_blank" rel="noreferrer noopener">@octo-cat</a>', 'a@b.com']],
  ['issue refs', 'see #12 and other/repo#3', ['<a href="https://github.com/o/r/issues/12"', '<a href="https://github.com/other/repo/issues/3"']],
  ['commit sha', 'at 35c0db8a and 1234567', ['<a href="https://github.com/o/r/commit/35c0db8a" target="_blank" rel="noreferrer noopener"><code>35c0db8</code></a>', 'and 1234567']],
  ['no refs inside code or links', '`#12` [@x](https://e.com)', ['<code>#12</code>', '>@x</a>'], ['issues/12', 'github.com/x"']],
  ['bare autolink', 'go to https://example.com/x.', ['<a href="https://example.com/x" target="_blank" rel="noreferrer noopener">https://example.com/x</a>.']],
  ['angle autolink', '<https://example.com/y>', ['>https://example.com/y</a>'], ['&lt;']],
  ['strikethrough', '~~gone~~', ['<del>gone</del>']],
  ['footnote', 'a[^1]\n\n[^1]: note', ['<a href="#user-content-fn-1" id="user-content-fnref-1"', '<li id="user-content-fn-1">']],
  ['horizontal rule', 'a\n\n---\n\nb', ['<hr/>']],
  ['bold, italic, inline code', '**b** *i* `c`', ['<strong>b</strong> <em>i</em> <code>c</code>']],
  ['soft line break stays a line break', 'one\ntwo', ['<p>one\ntwo</p>']],
]

test.each(gfm)('gfm: %s', (_, input, expected, absent = [], repo = 'o/r') => {
  const out = html(input, repo || undefined)
  const rendered = structure(out)
  for (const text of expected) expect(rendered).toContain(text)
  for (const text of absent) expect(out).not.toContain(text)
})

test('deep nesting past the cap renders as text instead of running out of stack', () => {
  const divs = html('<div>'.repeat(5_000) + 'deep')
  expect(divs).toContain('deep')
  expect(divs.split('<div>').length).toBeLessThan(40)
  expect(structure(html('> '.repeat(32) + 'ok'))).toContain('<blockquote>\nok\n</blockquote>')
})

// Same caps as the csv/tsv preview: 100 columns, then the rows that fit in 10 000 cells.
const wideTables: [string, string, number, string][] = [
  ['500 columns, 31 000 rows', '|a'.repeat(500) + '\n' + '|-'.repeat(500) + '\n' + 'x\n'.repeat(31_000), 99 * 100,
    'table cut: showing 99 of 31000 rows and 100 of 500 columns.'],
  ['62 000 columns, header only', '|a'.repeat(62_000) + '\n' + '|-'.repeat(62_000), 0,
    'table cut: showing 100 of 62000 columns.'],
]

test.each(wideTables)('a table of %s is cut and says so', (_, input, cells, note) => {
  const out = html(input)
  expect(out.match(/<th(?=[\s>])/g)?.length ?? 0).toBe(100)
  expect(out.match(/<td(?=[\s>])/g)?.length ?? 0).toBe(cells)
  expect(out).toContain(`<em>${note}</em>`)
})

// Crafted bodies that make the parser (upstream micromark) slow or overflow its stack. The page bounds
// them with the worker deadline (tested below); here the pipeline must end: a tree, or a throw that the
// worker answers as "no tree".
const slow: [string, string][] = [
  ['ordered lists after a lone CR', 'a\r' + '1. '.repeat(8000)],
  ['mixed emphasis _a*', '_a*'.repeat(1365)],
  ['mixed emphasis *_', '*_'.repeat(2048)],
  ['autolink literal www.a_', 'www.a_'.repeat(683)],
  ['emphasis a*', 'a*'.repeat(2048)],
  ['quotes without spaces', '>'.repeat(30_000)],
]

test.each(slow)('the pipeline ends on %s', (_, text) => {
  let tree: Hast | undefined
  try {
    tree = parseMarkdown(text, { repo: 'o/r' })
  } catch (error) {
    expect(error).toBeInstanceOf(RangeError)
  }
  if (tree) expect(tree.type).toBe('root')
}, 60_000) // Not a speed bound: the CR row takes seconds (that is why the worker has a deadline).

// A fake worker: answers each request (its text, code or table) with `answer`, or never when it returns
// undefined. With `load: false` the worker fails before it has loaded (its script is gone).
type Answer = Hast | Table | string | null | 'error' | undefined
function fakeWorkers(answer: (input: string) => Answer, load = true) {
  const started: { terminated: boolean }[] = []
  const start = () => {
    const worker = {
      terminated: false, onmessage: null as ((event: { data: unknown }) => void) | null, onerror: null as (() => void) | null,
      postMessage({ id, text, code, table }: { id: number; text?: string; code?: string; table?: string }) {
        const reply = answer(text ?? code ?? table!)
        queueMicrotask(() => {
          if (worker.terminated) return
          if (reply === 'error') worker.onerror?.()
          else if (reply !== undefined) worker.onmessage?.({ data: { id, value: reply } })
        })
      },
      terminate() { worker.terminated = true },
    }
    started.push(worker)
    queueMicrotask(() => load ? worker.onmessage?.({ data: { id: 0 } }) : worker.onerror?.())
    return worker as unknown as Worker
  }
  return { start, started }
}
type TextWorker = ReturnType<typeof createTextWorker>
const parsed = (worker: TextWorker, text: string) => new Promise<Hast | null>((done) => worker.parse(text, {}, done))
const highlighted = (worker: TextWorker, code: string) => new Promise<string | null>((done) => worker.highlight(code, 'ts', done))
const tabled = (worker: TextWorker, text: string) => new Promise<Table | null>((done) => worker.table(text, '\t', done))
const root: Hast = { type: 'root', children: [] }

test('a body past the deadline shows as text, and a fresh worker parses the next body', async () => {
  const { start, started } = fakeWorkers((text) => text === 'slow' ? undefined : root)
  const worker = createTextWorker(start, 1)
  expect(await parsed(worker, 'slow')).toBeNull()
  expect(started[0].terminated).toBe(true)
  expect(await parsed(worker, 'fast')).toBe(root)
  expect(started.length).toBe(2)
})

test('a worker failure shows the body as text and restarts the worker', async () => {
  const { start, started } = fakeWorkers((text) => text === 'boom' ? 'error' : root)
  const worker = createTextWorker(start, 60_000)
  const [failed, next] = await Promise.all([parsed(worker, 'boom'), parsed(worker, 'next')])
  expect(failed).toBeNull()
  expect(next).toBe(root)
  expect(started.map((one) => one.terminated)).toEqual([true, false])
})

// [case, the worker's answer to the code, deadline]: code that is not highlighted in time shows as text.
const plainCode: [string, Answer, number][] = [
  ['past the deadline', undefined, 1],
  ['worker error', 'error', 60_000],
  ['unknown language', null, 60_000],
]

test.each(plainCode)('highlight: %s -> plain text, and the next request is highlighted', async (_, answer, deadline) => {
  const { start } = fakeWorkers((code) => code === 'hostile' ? answer : '<span>ok</span>')
  const worker = createTextWorker(start, deadline)
  expect(await highlighted(worker, 'hostile')).toBeNull()
  expect(await highlighted(worker, 'next')).toBe('<span>ok</span>')
})

test('a worker that fails before it loads is not started again; every request shows as text', async () => {
  const { start, started } = fakeWorkers(() => root, false)
  const worker = createTextWorker(start, 60_000)
  expect(await parsed(worker, 'a')).toBeNull()
  expect(await Promise.all([parsed(worker, 'b'), highlighted(worker, 'c')])).toEqual([null, null])
  worker.warm()
  expect(started.length).toBe(1)
})

test('a cancelled body is dropped or its reply ignored', async () => {
  const seen: string[] = []
  const { start } = fakeWorkers((text) => (seen.push(text), root))
  const worker = createTextWorker(start, 60_000)
  const replies: string[] = []
  const cancelRunning = worker.parse('running', {}, () => replies.push('running'))
  const cancelQueued = worker.parse('queued', {}, () => replies.push('queued'))
  cancelRunning()
  cancelQueued()
  expect(await parsed(worker, 'last')).toBe(root)
  expect(replies).toEqual([])
  expect(seen).toEqual(['running', 'last'])
})

// [case, tsv text, rows, columns, cells, cut]: the worker's table keeps at most 10 000 cells and 100 columns.
const wide = Array.from({ length: 500_000 }, (_, n) => n).join('\t')
const grid = Array.from({ length: 205 }, () => Array.from({ length: 2400 }, (_, n) => n).join('\t')).join('\n')
const tables: [string, string, number, number, number, boolean][] = [
  ['small', 'a\tb\n1\t2', 2, 2, 4, false],
  ['one line of 500 000 columns', wide, 1, 100, 100, true],
  ['2 400 columns x 205 rows', grid, 100, 100, 10_000, true],
  ['202 rows of 50 columns', Array.from({ length: 202 }, () => 'x\t'.repeat(49) + 'x').join('\n'), 200, 50, 10_000, true],
]

test.each(tables)('table: %s is cut to the cell cap, with the count for the note', async (_, text, rows, columns, cells, cut) => {
  const { start } = fakeWorkers((table) => previewTable(table, '\t'))
  const table = (await tabled(createTextWorker(start, 60_000), text))!
  expect([table.rows.length, Math.max(...table.rows.map((row) => row.length)), table.cells, table.cut]).toEqual([rows, columns, cells, cut])
})

test('table: past the deadline -> null (the page shows the file as text), and the next table parses', async () => {
  const { start } = fakeWorkers((table) => table === 'slow' ? undefined : previewTable(table, '\t'))
  const worker = createTextWorker(start, 1)
  expect(await tabled(worker, 'slow')).toBeNull()
  expect((await tabled(worker, 'a\tb'))?.rows).toEqual([['a', 'b']])
})

// The worker decides which diagrams draw by themselves: the first two of a body, each at most 2 000
// characters. The others show their source and a "draw diagram" button. No regex reads the source.
const diagram = (body: string) => '```mermaid\n' + body + '\n```\n\n'
const flow = 'flowchart LR\n  A --> B'
const mermaid: [string, string, ('draw' | 'ask')[]][] = [
  ['3 diagrams: 2 draw, 1 button', diagram(flow).repeat(3), ['draw', 'draw', 'ask']],
  ['2 001 characters: button', diagram('x'.repeat(2001)), ['ask']],
  ['2 000 characters: draws', diagram('x'.repeat(2000)), ['draw']],
  ['a large first diagram still counts as one of the two', diagram('x'.repeat(2001)) + diagram(flow).repeat(2), ['ask', 'draw', 'ask']],
  ['a directive before mindmap is just text', diagram('%%{init: {}}%%mindmap\n' + '  a\n'.repeat(400)), ['draw']],
]

test.each(mermaid)('mermaid: %s', (_, text, expected) => {
  const found: string[] = []
  const walk = (node: Hast) => { if (node.mermaid) found.push(node.mermaid); node.children?.forEach(walk) }
  walk(parseMarkdown(text))
  expect(found).toEqual(expected)
  expect(html(text).split('draw diagram</button>').length - 1).toBe(expected.filter((one) => one === 'ask').length)
})

test('mentions and refs link only for github text', () => {
  expect(html('@a #1 35c0db8')).not.toContain('<a ')
})

// Our own steps (references, the depth cap, the table cut) must stay linear. Upstream micromark and
// highlight.js grammars are super-linear on some inputs (nesting, `*_`, `www.a_`, a ts fence of `_`):
// those are bounded by the worker deadline instead, not by this test.
test('our own steps at the 64 KiB field cap stay linear', () => {
  // ratio instead of wall clock, so a slow CI runner cannot trip it: linear is ~8x, quadratic is ~64x
  const units = ['[', '![', '[a](', '*', '`', '<', '_a', '#1 ', ':a', '<div>', '<details>', '|a|b\n|-|-\n' + 'x\n'.repeat(40)]
  const run = (bytes: number) => {
    const texts = units.map((unit) => unit.repeat(Math.ceil(bytes / unit.length)))
    const start = performance.now()
    for (const text of texts) {
      try {
        html(text, 'o/r')
      } catch { /* a stack overflow (13 000 nested <div>) ends the parse: the worker answers "no tree" */ }
    }
    return performance.now() - start
  }
  const median = (bytes: number) => [run(bytes), run(bytes), run(bytes)].sort((a, b) => a - b)[1]
  run(8192)
  const ratio = median(65536) / median(8192)
  expect(ratio).toBeLessThan(24)
}, 60_000)

// Diagram text is untrusted: its directive or frontmatter must not add CSS (themeCSS can load remote urls)
// or change the theme or font; mermaid's own secure keys stay locked too.
test.each([
  ['directive', "%%{init: {'themeCSS': '* { background: url(http://beacon.test/) }', 'fontFamily': 'x', 'themeVariables': {'primaryColor': 'red'}, 'securityLevel': 'loose'}}%%\nflowchart LR\n  A --> B"],
  ['frontmatter', "---\nconfig:\n  themeCSS: '* { background: url(http://beacon.test/) }'\n  fontFamily: x\n  themeVariables:\n    primaryColor: red\n  securityLevel: loose\n---\nflowchart LR\n  A --> B"],
])('mermaid %s cannot change locked config', async (_, code) => {
  mermaidLib.initialize(mermaidConfig(false))
  await mermaidLib.parse(code)
  const config = mermaidLib.mermaidAPI.getConfig()
  expect(config.themeCSS).toBeUndefined()
  expect(config.fontFamily).toBe('inherit')
  expect(config.themeVariables?.primaryColor).not.toBe('red')
  expect(config.securityLevel).toBe('strict')
})
