import { expect, test } from 'bun:test'
import { renderToStaticMarkup } from 'react-dom/server'
import { Markdown } from '../src/Markdown'

const html = (text: string) => renderToStaticMarkup(<Markdown text={text} />)

test('raw HTML in markdown stays literal text', () => {
  const out = html('hi <script>alert(1)</script>\n\n<img src=x onerror=alert(1)>\n\n**<b>x</b>**')
  expect(out).not.toContain('<script')
  expect(out).not.toContain('<img')
  expect(out).not.toContain('<b>')
  expect(out).toContain('&lt;script&gt;alert(1)&lt;/script&gt;')
})

test('only http(s) URLs become links', () => {
  const out = html('[a](javascript:alert(1)) [b](data:text/html,x) [c](/relative) [d](https://example.com/x) see http://example.org.')
  expect(out.match(/<a /g)).toHaveLength(2)
  expect(out).not.toContain('href="javascript')
  expect(out).not.toContain('href="data')
  expect(out).toContain('<a href="https://example.com/x" target="_blank" rel="noreferrer noopener">d</a>')
  expect(out).toContain('<a href="http://example.org/" target="_blank" rel="noreferrer noopener">http://example.org</a>.')
})

test('nested and unclosed markup renders without throwing', () => {
  const inputs = ['```js\nlet x = 1\n', '**bold *both* bold', '> > - [x](', '***__**_**`', '1. a\n   more\n- b\n\n# ', '[**[a](https://e.com)**](https://f.com)', '_a_b_ snake_case_name']
  for (const text of inputs) expect(() => html(text)).not.toThrow()
  expect(html('```js\nlet x = 1\n')).toBe('<div class="markdown"><pre><code>let x = 1\n</code></pre></div>')
  expect(html('**a *b* c**')).toBe('<div class="markdown"><p><strong>a <em>b</em> c</strong></p></div>')
  expect(html('snake_case_name')).toBe('<div class="markdown"><p>snake_case_name</p></div>')
})

test('unmatched link markup at the 64 KiB field cap renders in linear time', () => {
  // ratio instead of wall clock, so a slow CI runner cannot trip it: linear is ~8x, the old quadratic scan was ~60x
  const units = ['[', '![', '[a](', '*', '`']
  const run = (bytes: number) => {
    const texts = units.map((unit) => unit.repeat(Math.ceil(bytes / unit.length)))
    const start = performance.now()
    for (const text of texts) html(text)
    return performance.now() - start
  }
  const median = (bytes: number) => [run(bytes), run(bytes), run(bytes), run(bytes), run(bytes)].sort((a, b) => a - b)[2]
  run(8192)
  const ratio = median(65536) / median(8192)
  expect(ratio).toBeLessThan(24)
}, 60_000)
