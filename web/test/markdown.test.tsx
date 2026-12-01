import { expect, test } from 'bun:test'
import { renderToStaticMarkup } from 'react-dom/server'
import { Markdown } from '../src/MarkdownView'

const html = (text: string, repo?: string) => renderToStaticMarkup(<Markdown text={text} repo={repo} event={865} itemUrl="https://linear.app/x/issue/PHO-1" />)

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
  expect(html('![logo](https://example.com/logo.svg)')).toContain('<img src="https://example.com/logo.svg" alt="logo" loading="lazy"/>')
})

// One row per markdown row of the render audit: [name, input, expected substrings, absent substrings, repo].
const gfm: [string, string, string[], string[]?, string?][] = [
  ['headings sit under the panel title', '# a\n\n## b', ['<h3>a</h3>', '<h4>b</h4>']],
  ['html comments drop', 'a <!-- hidden --> b\n\n<!-- block -->', ['<p>a  b</p>'], ['hidden', 'block', '&lt;!--']],
  ['bullet list', '- a\n- b', ['<ul>\n<li>a</li>\n<li>b</li>\n</ul>']],
  ['nested lists keep their level', '1. one\n   1. one-a\n2. two\n   - deep\n     - deeper', ['<li>one\n<ol>\n<li>one-a</li>\n</ol>\n</li>', '<li>deep\n<ul>\n<li>deeper</li>']],
  ['ordered list start', '3. c\n4. d', ['<ol start="3">']],
  ['task list', '- [ ] open\n- [x] done', ['<input type="checkbox" disabled=""/> open', '<input type="checkbox" disabled="" checked=""/> done']],
  ['table', '| a | b |\n|:-|-:|\n| 1 | **2** |', ['<th style="text-align:left">a</th>', '<td style="text-align:right"><strong>2</strong></td>']],
  ['nested quote', '> a\n> > b', ['<blockquote>\n<p>a</p>\n<blockquote>\n<p>b</p>']],
  ['code fence keeps its text', '```python\ndef f(): pass\n```', ['<pre><code>def f(): pass</code></pre>']],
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
  for (const text of expected) expect(out).toContain(text)
  for (const text of absent) expect(out).not.toContain(text)
})

test('deep nesting renders as text instead of running out of stack', () => {
  expect(html('> '.repeat(20_000) + 'x')).toContain('<p>&gt; &gt; ')
  expect(html('1. '.repeat(20_000))).toContain('<p>1. 1. ')
  const divs = html('<div>'.repeat(5_000) + 'deep')
  expect(divs).toContain('deep')
  expect(divs.split('<div>').length).toBeLessThan(40)
  expect(html('> '.repeat(32) + 'ok')).toContain('<blockquote>\nok\n</blockquote>')
})

// The nesting check must be linear: a regex with ambiguous whitespace backtracked for seconds to
// minutes per line (`>  ` x32), and quotes without spaces (`>>>`) slipped past it. A hang fails here.
test('the nesting check is fast on lines just under and far over the cap', () => {
  expect(html('>  '.repeat(40) + 'x')).toContain('<p>&gt;  &gt;  ')
  expect(html('>'.repeat(30_000))).toContain('<p>&gt;&gt;&gt;')
  expect(html(('>  '.repeat(32) + 'x\n').repeat(4))).toContain('<blockquote>\nx\nx')
  expect(html('> - 1. '.repeat(12) + 'x')).toContain('<p>&gt; - 1. ')
  expect(html('-'.repeat(80))).toContain('<hr')
}, 500)

test('mentions and refs link only for github text', () => {
  expect(html('@a #1 35c0db8')).not.toContain('<a ')
})

test('adversarial input at the 64 KiB field cap renders in linear time', () => {
  // ratio instead of wall clock, so a slow CI runner cannot trip it: linear is ~8x, quadratic is ~64x
  const units = ['[', '![', '[a](', '*', '`', '<', '_a', '#1 ', ':a', '> ', '1. ', '<div>', '<details>', '>', '>  ']
  const run = (bytes: number) => {
    const texts = units.map((unit) => unit.repeat(Math.ceil(bytes / unit.length)))
    const start = performance.now()
    for (const text of texts) html(text, 'o/r')
    return performance.now() - start
  }
  const median = (bytes: number) => [run(bytes), run(bytes), run(bytes)].sort((a, b) => a - b)[1]
  run(8192)
  const ratio = median(65536) / median(8192)
  expect(ratio).toBeLessThan(24)
}, 60_000)
