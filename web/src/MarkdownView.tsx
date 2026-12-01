import { useEffect, useMemo, useState } from 'react'
import ReactMarkdown, { type Components } from 'react-markdown'
import rehypeRaw from 'rehype-raw'
import rehypeSanitize from 'rehype-sanitize'
import remarkGfm from 'remark-gfm'
import { Code } from './Code'

// Untrusted markdown (PR, issue, comment and ticket bodies, markdown files) the way GitHub shows it:
// GFM, plus raw HTML that passes the sanitizer's GitHub schema (details, summary, img, br, sub, sup, kbd;
// no script, style, iframe, on* attributes, javascript: or data: URLs; comments drop).
// `repo` (owner/name) is the GitHub repository the text belongs to: it links @user, #123, owner/repo#123
// and commit shas, and resolves relative links and images. `event` is the activity event the text comes
// from: images on auth-gated hosts load through its image proxy. `itemUrl` is the original page.
type Context = { repo?: string; event?: number | string; itemUrl?: string }

export type MarkdownProps = { text: string } & Context

export function Markdown({ text, ...context }: MarkdownProps) {
  const { repo, event, itemUrl } = context
  const components = useMemo(() => makeComponents({ repo, event, itemUrl }), [repo, event, itemUrl])
  const remarkPlugins = useMemo(() => [remarkGfm, [remarkRefs, repo] as const], [repo])
  // Parse once per text, not on every parent render (a large body takes tens of milliseconds).
  const content = useMemo(() => {
    try {
      if (deeplyNested(text)) throw new Error('nested too deeply')
      // A plain call, not an element: ReactMarkdown has no hooks, and its errors can be caught here.
      return ReactMarkdown({ children: text, remarkPlugins: remarkPlugins as never, rehypePlugins, remarkRehypeOptions, components })
    } catch {
      // The parser's tree walks recurse: thousands of nested quotes or lists run out of stack. Show the text.
      return <p>{text}</p>
    }
  }, [text, components, remarkPlugins])
  return <div className="markdown">{content}</div>
}

const rehypePlugins = [rehypeRaw, rehypeSanitize, () => (tree: Hast) => flattenDeep(tree)]

type Hast = { type: string; tagName?: string; value?: string; properties?: { className?: unknown }; children?: Hast[] }
const maxDepth = 32
// A line that opens more than `maxDepth` quotes or lists: the parser slows down with the square of the
// depth. A hand scan, not a regex, so it reads each character once (a regex here backtracked for minutes).
function deeplyNested(text: string) {
  const blank = (i: number) => text[i] === ' ' || text[i] === '\t'
  let depth = 0
  let i = 0
  while (i < text.length) {
    while (blank(i)) i++
    const start = i
    while (i - start < 9 && text[i] >= '0' && text[i] <= '9') i++
    const ordered = i > start && (text[i] === '.' || text[i] === ')')
    const bullet = i === start && (text[i] === '-' || text[i] === '*' || text[i] === '+')
    // A quote marker needs no space after it (`>>>` nests); a list marker does.
    if (text[i] === '>' && i === start) i++
    else if ((ordered || bullet) && blank(i + 1)) i += 2
    else {
      depth = -1 // Not a marker: skip to the next line.
      while (i < text.length && text[i] !== '\n') i++
    }
    if (++depth > maxDepth) return true
    if (text[i] === '\n') { depth = 0; i++ }
  }
  return false
}

// Elements nested deeper than `maxDepth` (a body of `> > > ...` or `1. 1. 1. ...`) become their plain
// text, so rendering cannot run out of stack. The walks stop at the cap or use their own stack.
function flattenDeep(node: Hast, depth = 0) {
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
// The sanitizer prefixes every id with `user-content-` (so text cannot clobber the page's own ids);
// footnote links get the same prefix in `a` below, as GitHub does.
const remarkRehypeOptions = { clobberPrefix: '' }
const idPrefix = 'user-content-'

// A small mdast walk: text outside links and code gets GitHub references and emoji shortcodes.
type MdNode = { type: string; value?: string; url?: string; children?: MdNode[] }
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
      walk(child)
      return [child]
    })
  }
  return walk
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

function linkHref(href: string | undefined, { repo }: Context) {
  if (!href) return null
  if (href.startsWith('#')) return href
  const url = absolute(href)
  if (url !== undefined) return url?.href ?? null
  return repo ? `https://github.com/${repo}/blob/HEAD/${repoPath(href)}` : null
}

function imageSource(src: string, { repo, event }: Context) {
  const url = absolute(src)
  if (url === null || url?.protocol === 'mailto:') return null
  if (url === undefined) return repo ? { src: `https://github.com/${repo}/raw/HEAD/${repoPath(src)}`, host: 'github' } : null
  const host = url.hostname.endsWith('linear.app') ? 'linear' : /(^|\.)github(usercontent)?\.com$/.test(url.hostname) ? 'github' : null
  if (gatedImage(url) && event !== undefined) return { src: `/activity/api/events/${encodeURIComponent(event)}/image?url=${encodeURIComponent(url.href)}`, original: url.href, host }
  return { src: url.href, original: url.href, host }
}

// An image inline; when it cannot load (an auth-gated host without the proxy, a private repo), its alt
// text and a link to where it can be seen.
function Image({ src, alt, title, width, height, context }: { src?: string; alt?: string; title?: string; width?: string | number; height?: string | number; context: Context }) {
  const [failed, setFailed] = useState(false)
  const source = src ? imageSource(src, context) : null
  useEffect(() => setFailed(false), [src])
  if (source && !failed) return <img src={source.src} alt={alt ?? ''} title={title} width={width} height={height} loading="lazy" onError={() => setFailed(true)} />
  const href = source?.host === 'linear' && context.itemUrl ? context.itemUrl : source && ('original' in source ? source.original : source.src)
  return <span className="image-fallback">
    {alt || 'image'}{source && href && <> · <a href={href} target="_blank" rel="noreferrer noopener">{source.host ? `open on ${source.host}` : 'open image'}</a></>}
  </span>
}

let mermaidCount = 0
let mermaidQueue: Promise<unknown> = Promise.resolve()

// A mermaid diagram as SVG. Mermaid loads only when a diagram is on the page; strict security sanitizes
// labels and turns off click handlers. Diagrams render one at a time (mermaid keeps global state).
function Mermaid({ code }: { code: string }) {
  const [svg, setSvg] = useState<string>()
  const [failed, setFailed] = useState(false)
  useEffect(() => {
    let live = true
    const dark = window.matchMedia('(prefers-color-scheme: dark)').matches
    mermaidQueue = mermaidQueue.then(async () => {
      if (!live) return
      const { default: mermaid } = await import('mermaid')
      mermaid.initialize({ startOnLoad: false, securityLevel: 'strict', theme: dark ? 'dark' : 'neutral', fontFamily: 'inherit' })
      await mermaid.parse(code)
      const drawn = await mermaid.render(`mermaid-${++mermaidCount}`, code)
      if (live) setSvg(drawn.svg)
    }).catch(() => live && setFailed(true))
    return () => { live = false }
  }, [code])
  if (svg) return <div className="mermaid" role="img" aria-label="diagram" dangerouslySetInnerHTML={{ __html: svg }} />
  return <>
    <pre><code>{code}</code></pre>
    {failed && <p className="muted">cannot draw this mermaid diagram; showing its source.</p>}
  </>
}

function makeComponents(context: Context): Components {
  return {
    // Headings sit under the page's own h1 and the panel's h2.
    h1: 'h3', h2: 'h4', h3: 'h5', h4: 'h6', h5: 'h6',
    a({ href, children, ...rest }) {
      const props = { ...rest, node: undefined } // The hast node is not an attribute.
      const url = linkHref(href, context)
      if (!url) return <>{children}</>
      return url.startsWith('#') ? <a href={url.startsWith(`#${idPrefix}`) ? url : `#${idPrefix}${url.slice(1)}`} {...props}>{children}</a> : <a href={url} target="_blank" rel="noreferrer noopener" {...props}>{children}</a>
    },
    img: ({ src, alt, title, width, height }) => <Image src={typeof src === 'string' ? src : undefined} alt={alt} title={title} width={width} height={height} context={context} />,
    pre({ node, children }) {
      const code = (node as Hast | undefined)?.children?.[0]
      if (code?.tagName !== 'code' || !code.children?.every((child) => child.type === 'text')) return <pre>{children}</pre>
      const text = code.children.map((child) => child.value).join('').replace(/\n$/, '')
      const classes = Array.isArray(code.properties?.className) ? code.properties.className as string[] : []
      const language = classes.find((name) => name.startsWith('language-'))?.slice(9).toLowerCase()
      return language === 'mermaid' ? <Mermaid code={text} /> : <pre><Code text={text} language={language} /></pre>
    },
  }
}
