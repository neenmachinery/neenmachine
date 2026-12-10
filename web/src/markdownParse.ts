import rehypeRaw from 'rehype-raw'
import rehypeSanitize from 'rehype-sanitize'
import remarkGfm from 'remark-gfm'
import remarkParse from 'remark-parse'
import remarkRehype from 'remark-rehype'
import { unified } from 'unified'
import { maxCells, maxColumns } from './csv'
import { highlight } from './highlight'

// The parse of untrusted markdown (PR, issue, comment and ticket bodies, markdown files) the way GitHub
// shows it: GFM, plus raw HTML that passes the sanitizer's GitHub schema (details, summary, img, br, sub,
// sup, kbd; no script, style, iframe, on* attributes, javascript: or data: URLs; comments drop).
// It runs in text.worker.ts: crafted bodies can make the parser slow (quadratic emphasis, deep
// nesting), and the page bounds that with a deadline there instead of guarding each pattern here.
// Every decision that reads the text is made here too (link and image targets, fence sources, which
// diagrams draw), so the page only maps the tree to elements.
// `repo` (owner/name) is the GitHub repository the text belongs to: it links @user, #123, owner/repo#123
// and commit shas, and resolves relative links and images. `event` is the activity event the text comes
// from: images on auth-gated hosts load through its image proxy. Returns sanitized hast as plain JSON.
export type ParseContext = { repo?: string; event?: number | string; agent?: boolean }

export function parseMarkdown(text: string, context: ParseContext = {}): Hast {
  const processor = unified().use(remarkParse).use(remarkGfm).use(remarkRefs, context.repo)
    // The sanitizer prefixes every id with `user-content-` (so text cannot clobber the page's own ids).
    .use(remarkRehype, { allowDangerousHtml: !context.agent, clobberPrefix: '' })
    .use(rehypeRaw).use(rehypeSanitize).use(() => (tree: Hast) => finish(tree, context))
  return processor.runSync(processor.parse(text), text) as Hast
}

// Fields the parse adds for the page (all after the sanitizer):
// - on the `code` of a fence whose children are all text: `source`, its text; `html`, highlight.js output
//   (escaped text and <span class>) for a known language; `mermaid` for a mermaid fence.
// - on an `img`: `link`, where the image can be seen when it cannot load; `host`, the site that link names.
export type Hast = {
  type: string; tagName?: string; value?: string; properties?: Record<string, unknown>; children?: Hast[]
  source?: string; html?: string; mermaid?: 'draw' | 'ask'; link?: string; host?: 'github' | 'linear'
}
const maxDepth = 32
// Mermaid lays out on the main thread (it needs the DOM). Only the first `autoDiagrams` diagrams of a body,
// each at most `diagramCap` characters, draw by themselves; every other one waits for a click.
export const diagramCap = 2000
const autoDiagrams = 2

// One walk over the sanitized tree. Elements nested deeper than `maxDepth` (a body of `> > > ...` or
// `1. 1. 1. ...`) become their plain text, so rendering cannot run out of stack; the walk stops at the
// cap or uses its own stack. It also drops source positions, which the page does not use (the tree
// crosses to the page as a copy).
function finish(tree: Hast, context: ParseContext) {
  let diagrams = 0
  const walk = (node: Hast & { position?: unknown }, depth: number) => {
    delete node.position
    if (node.tagName === 'pre') {
      const code = fence(node)
      if (code?.mermaid && !context.agent) code.mermaid = diagrams++ < autoDiagrams && code.source!.length <= diagramCap ? 'draw' : 'ask'
    }
    if (node.tagName === 'a') resolveLink(node, context)
    if (node.tagName === 'img' && !context.agent) resolveImage(node, context)
    if (!node.children) return
    if (depth < maxDepth) {
      for (const child of node.children) walk(child, depth + 1)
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
  walk(tree, 0)
}

// A fence's `code` with its source, highlighted or marked as a diagram.
function fence(pre: Hast) {
  const code = pre.children?.[0]
  if (code?.tagName !== 'code' || !code.children?.every((child) => child.type === 'text')) return undefined
  const classes = Array.isArray(code.properties?.className) ? code.properties.className as string[] : []
  const language = classes.find((name) => name.startsWith('language-'))?.slice(9).toLowerCase()
  code.source = code.children.map((child) => child.value).join('').replace(/\n$/, '')
  if (language === 'mermaid') code.mermaid = 'ask'
  else if (language) code.html = highlight(code.source, language) ?? undefined
  return code
}

const idPrefix = 'user-content-' // Footnote links get the sanitizer's id prefix, as GitHub does.

const gatedImage = (url: URL) => url.hostname === 'private-user-images.githubusercontent.com' || url.hostname === 'uploads.linear.app' ||
  (url.hostname === 'github.com' && url.pathname.startsWith('/user-attachments/'))

const absolute = (url: string) => {
  try {
    const parsed = new URL(url)
    return ['http:', 'https:', 'mailto:'].includes(parsed.protocol) ? parsed : null
  } catch {
    return undefined // Relative.
  }
}

// A relative path in a GitHub body points into the repo's default branch.
const repoPath = (path: string) => path.replace(/^(\.\/|\/)+/, '')

// A link's target: a page anchor, an absolute web or mail URL, or a path in the repo; else no href.
const appPath = /^\/(?:tasks|activity|artifacts|board|pages|(?:artifacts|board|pages)\/[\w-]+)\/?(?:[?#].*)?$/

function resolveLink(a: Hast, { repo, agent }: ParseContext) {
  const props = a.properties ??= {}
  const href = typeof props.href === 'string' ? props.href : ''
  let url: string | null = null
  if (href.startsWith('#')) url = href.startsWith(`#${idPrefix}`) ? href : `#${idPrefix}${href.slice(1)}`
  else if (agent && appPath.test(href)) url = href
  else if (href) {
    const parsed = absolute(href)
    url = parsed !== undefined ? parsed?.href ?? null : repo ? `https://github.com/${repo}/blob/HEAD/${repoPath(href)}` : null
  }
  if (url) props.href = url
  else delete props.href
}

// An image's source: auth-gated hosts go through the event's image proxy, relative paths into the repo.
function resolveImage(img: Hast, { repo, event }: ParseContext) {
  const props = img.properties ??= {}
  const src = typeof props.src === 'string' ? props.src : ''
  delete props.src
  const url = src ? absolute(src) : null
  if (url === null || url?.protocol === 'mailto:') return
  if (url === undefined) {
    if (!repo) return
    props.src = img.link = `https://github.com/${repo}/raw/HEAD/${repoPath(src)}`
    img.host = 'github'
    return
  }
  const host = url.hostname.endsWith('linear.app') ? 'linear' : /(^|\.)github(usercontent)?\.com$/.test(url.hostname) ? 'github' : undefined
  props.src = gatedImage(url) && event !== undefined ? `/activity/api/events/${encodeURIComponent(event)}/image?url=${encodeURIComponent(url.href)}` : url.href
  img.link = url.href
  if (host) img.host = host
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

// Every row of a table becomes as many cells as the header has columns, so a wide header over many
// short lines makes millions of elements. Keep `maxColumns` columns and the rows that fit in `maxCells`
// (the csv/tsv caps); returns the note.
function cutTable(table: MdNode): MdNode | undefined {
  const rows = table.children!
  const width = table.align?.length ?? 0
  const columns = Math.min(width, maxColumns)
  const keep = Math.max(1, Math.floor(maxCells / Math.max(1, columns)))
  if (rows.length <= keep && width <= columns) return undefined
  table.align = table.align?.slice(0, columns)
  table.children = rows.slice(0, keep)
  for (const row of table.children) row.children = row.children?.slice(0, columns)
  const cut = [rows.length > keep && `${keep - 1} of ${rows.length - 1} rows`, width > columns && `${columns} of ${width} columns`]
  const value = `table cut: showing ${cut.filter(Boolean).join(' and ')}.`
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
