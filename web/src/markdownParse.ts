import rehypeRaw from 'rehype-raw'
import rehypeSanitize from 'rehype-sanitize'
import remarkGfm from 'remark-gfm'
import remarkParse from 'remark-parse'
import remarkRehype from 'remark-rehype'
import { unified } from 'unified'
import { highlight } from './highlight'

// The parse of untrusted markdown (PR, issue, comment and ticket bodies, markdown files) the way GitHub
// shows it: GFM, plus raw HTML that passes the sanitizer's GitHub schema (details, summary, img, br, sub,
// sup, kbd; no script, style, iframe, on* attributes, javascript: or data: URLs; comments drop).
// It runs in markdown.worker.ts: crafted bodies can make the parser slow (quadratic emphasis, deep
// nesting), and the page bounds that with a deadline there instead of guarding each pattern here.
// `repo` (owner/name) is the GitHub repository the text belongs to: it links @user, #123, owner/repo#123
// and commit shas. Returns sanitized hast as plain JSON.
export function parseMarkdown(text: string, repo?: string): Hast {
  const processor = unified().use(remarkParse).use(remarkGfm).use(remarkRefs, repo)
    // The sanitizer prefixes every id with `user-content-` (so text cannot clobber the page's own ids).
    .use(remarkRehype, { allowDangerousHtml: true, clobberPrefix: '' })
    .use(rehypeRaw).use(rehypeSanitize).use(() => (tree: Hast) => flattenDeep(tree))
  return processor.runSync(processor.parse(text), text) as Hast
}

// `html` is set on the `code` of a fence in a known language: highlight.js output (escaped text and <span class>).
export type Hast = { type: string; tagName?: string; value?: string; properties?: { className?: unknown }; children?: Hast[]; html?: string }
const maxDepth = 32

// Elements nested deeper than `maxDepth` (a body of `> > > ...` or `1. 1. 1. ...`) become their plain
// text, so rendering cannot run out of stack. The walks stop at the cap or use their own stack.
// It also drops source positions, which the page does not use: the tree crosses to the page as a copy,
// and highlights code fences.
function flattenDeep(node: Hast & { position?: unknown }, depth = 0) {
  delete node.position
  if (node.tagName === 'pre') highlightFence(node)
  if (!node.children) return
  if (depth < maxDepth) {
    for (const child of node.children) flattenDeep(child, depth + 1)
    return
  }
  let text = ''
  const stack = [...node.children].reverse()
  while (stack.length > 0) {
    const next = stack.pop()!
    if (next.type === 'text') text += next.value
    else if (next.children) stack.push(...[...next.children].reverse())
  }
  node.children = [{ type: 'text', value: text }]
}

function highlightFence(pre: Hast) {
  const code = pre.children?.[0]
  if (code?.tagName !== 'code' || !code.children?.every((child) => child.type === 'text')) return
  const classes = Array.isArray(code.properties?.className) ? code.properties.className as string[] : []
  const language = classes.find((name) => name.startsWith('language-'))?.slice(9).toLowerCase()
  const html = language && highlight(code.children.map((child) => child.value).join('').replace(/\n$/, ''), language)
  if (html) code.html = html
}

// A small mdast walk: text outside links and code gets GitHub references and emoji shortcodes, and
// long wide tables are cut.
type MdNode = { type: string; value?: string; url?: string; align?: unknown[]; children?: MdNode[] }
const opaque = new Set(['link', 'linkReference', 'inlineCode', 'code', 'html', 'definition'])
// owner/repo#1, #1, @user, a commit sha, then :shortcode:. Each branch is bounded, so the scan stays linear.
const refPattern = /(?<![\w/.@#-])(?:([\w.-]{1,100}\/[\w.-]{1,100})#(\d{1,9})|#(\d{1,9})|@([A-Za-z\d](?:[A-Za-z\d]|-(?=[A-Za-z\d])){0,38})|([\da-f]{7,40}))(?![\w/@-])|:([a-z\d_+-]{1,40}):/g

function remarkRefs(repo?: string) {
  const split = (text: string): MdNode[] => {
    const out: MdNode[] = []
    let last = 0
    const link = (url: string, child: MdNode) => ({ type: 'link', url, children: [child] })
    for (const match of text.matchAll(refPattern)) {
      const [whole, otherRepo, otherNumber, number, user, sha, shortcode] = match
      let node: MdNode | undefined
      if (shortcode) node = emoji[shortcode] ? { type: 'text', value: emoji[shortcode] } : undefined
      else if (!repo) node = undefined
      else if (otherRepo) node = link(`https://github.com/${otherRepo}/issues/${otherNumber}`, { type: 'text', value: whole })
      else if (number) node = link(`https://github.com/${repo}/issues/${number}`, { type: 'text', value: whole })
      else if (user) node = link(`https://github.com/${user}`, { type: 'text', value: whole })
      // A sha has a digit and a letter, so numbers and hex-looking words stay text.
      else if (sha && /\d/.test(sha) && /[a-f]/.test(sha)) node = link(`https://github.com/${repo}/commit/${sha}`, { type: 'inlineCode', value: sha.slice(0, 7) })
      if (!node) continue
      if (match.index > last) out.push({ type: 'text', value: text.slice(last, match.index) })
      out.push(node)
      last = match.index + whole.length
    }
    if (last === 0) return [{ type: 'text', value: text }]
    if (last < text.length) out.push({ type: 'text', value: text.slice(last) })
    return out
  }
  const walk = (node: MdNode) => {
    if (!node.children || opaque.has(node.type)) return
    node.children = node.children.flatMap((child) => {
      if (child.type === 'text') return split(child.value!)
      const cut = child.type === 'table' ? cutTable(child) : undefined
      walk(child)
      return cut ? [child, cut] : [child]
    })
  }
  return walk
}

const maxCells = 10_000
// Every row of a table becomes as many cells as the header has columns, so a wide header over many
// short lines makes millions of elements. Keep the rows that fit in `maxCells`; returns the note.
function cutTable(table: MdNode): MdNode | undefined {
  const rows = table.children!
  const keep = Math.max(1, Math.floor(maxCells / Math.max(1, table.align?.length ?? 0)))
  if (rows.length <= keep) return undefined
  table.children = rows.slice(0, keep)
  const value = `table cut: showing ${keep - 1} of ${rows.length - 1} rows.`
  return { type: 'paragraph', children: [{ type: 'emphasis', children: [{ type: 'text', value }] }] }
}

// shortcut: a few common GitHub shortcodes; others stay literal. Upgrade to gemoji if bodies use more.
const emoji: Record<string, string> = {
  '+1': '👍', thumbsup: '👍', '-1': '👎', thumbsdown: '👎', smile: '😄', laughing: '😆', joy: '😂', wink: '😉', heart: '❤️',
  tada: '🎉', rocket: '🚀', sparkles: '✨', fire: '🔥', eyes: '👀', bug: '🐛', memo: '📝', bulb: '💡', warning: '⚠️',
  white_check_mark: '✅', heavy_check_mark: '✔️', x: '❌', zap: '⚡', boom: '💥', star: '⭐', '100': '💯', pray: '🙏',
  ok_hand: '👌', wave: '👋', thinking: '🤔', construction: '🚧', lock: '🔒', recycle: '♻️', hammer: '🔨', wrench: '🔧',
  art: '🎨', lipstick: '💄', truck: '🚚', fire_engine: '🚒', point_right: '👉', question: '❓', exclamation: '❗',
  arrow_right: '➡️', hourglass: '⌛', package: '📦', chart_with_upwards_trend: '📈', ship: '🚢', test_tube: '🧪',
}
