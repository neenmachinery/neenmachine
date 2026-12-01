import { toJsxRuntime } from 'hast-util-to-jsx-runtime'
import { type ComponentType, type JSX, useEffect, useMemo, useState } from 'react'
import { Fragment, jsx, jsxs } from 'react/jsx-runtime'
import { Code } from './Code'
import type { Hast } from './markdownParse'

// Untrusted markdown (PR, issue, comment and ticket bodies, markdown files) the way GitHub shows it.
// `repo` (owner/name) is the GitHub repository the text belongs to: it links @user, #123, owner/repo#123
// and commit shas, and resolves relative links and images. `event` is the activity event the text comes
// from: images on auth-gated hosts load through its image proxy. `itemUrl` is the original page.
type Context = { repo?: string; event?: number | string; itemUrl?: string }

export type MarkdownProps = { text: string } & Context

// The parse runs in a worker with a deadline (see `createParser`); a body it cannot finish shows as text.
export function Markdown({ text, ...context }: MarkdownProps) {
  const { repo, event, itemUrl } = context
  const [parsed, setParsed] = useState<{ text: string; repo?: string; tree: Hast | null }>()
  useEffect(() => parser.parse(text, repo, (tree) => setParsed({ text, repo, tree })), [text, repo])
  const tree = parsed && parsed.text === text && parsed.repo === repo ? parsed.tree : undefined
  const content = useMemo(() => tree && renderTree(tree, { repo, event, itemUrl }), [tree, repo, event, itemUrl])
  // One wrapper in every state, so the body never remounts (an opened <details> stays open).
  return <div className="markdown" aria-busy={tree === undefined}>
    {tree === null ? <><p className="muted">too complex to render; showing the text.</p><pre className="markdown-plain">{text}</pre></> : content}
  </div>
}

// The sanitized tree as React elements with this page's components (what react-markdown does inside).
export function renderTree(tree: Hast, context: Context) {
  const components = makeComponents(context) as never
  return toJsxRuntime(tree as never, { Fragment, jsx, jsxs, components, ignoreInvalidStyle: true, passKeys: true, passNode: true })
}

type Done = (tree: Hast | null) => void
type Job = { id: number; text: string; repo?: string; done: Done }

// Parses in a worker, one body at a time. Each parse has `deadline` ms once the worker has started;
// past it, or when the worker fails, the worker is terminated, the body gets null (shown as text) and a
// fresh worker takes the next body. A crafted body (quadratic emphasis, deep nesting, a huge table)
// therefore costs at most `deadline` of a background thread, never the page.
export function createParser(start: () => Worker, deadline = 1000) {
  let worker: Worker | undefined
  let ready = false
  let current: (Job & { timer?: ReturnType<typeof setTimeout> }) | undefined
  const queue: Job[] = []
  let ids = 0
  const settle = (tree: Hast | null) => {
    const job = current!
    clearTimeout(job.timer)
    current = undefined
    job.done(tree)
    next()
  }
  const fail = () => {
    worker?.terminate()
    worker = undefined
    if (current) settle(null)
  }
  // The clock starts when the worker has loaded, so a slow network on the first body is not a timeout.
  const time = () => { if (current && ready) current.timer ??= setTimeout(fail, deadline) }
  const warm = () => {
    if (worker) return worker
    worker = start()
    ready = false
    worker.onmessage = ({ data }: MessageEvent<{ id: number; tree?: Hast }>) => {
      if (data.id === 0) { ready = true; time() } else if (data.id === current?.id) settle(data.tree ?? null)
    }
    worker.onerror = fail
    return worker
  }
  const next = () => {
    if (current || queue.length === 0) return
    current = queue.shift()!
    warm().postMessage({ id: current.id, text: current.text, repo: current.repo })
    time()
  }
  return {
    warm: () => void warm(),
    // Returns a cancel function: a queued body drops; a running body's reply is ignored.
    parse(text: string, repo: string | undefined, done: Done) {
      const job: Job = { id: ++ids, text, repo, done }
      queue.push(job)
      next()
      return () => {
        if (queue.includes(job)) queue.splice(queue.indexOf(job), 1)
        else if (current?.id === job.id) current.done = () => {}
      }
    },
  }
}

// One worker for the page, kept for the life of the tab: bodies on a panel and on the next panels reuse
// it, so only the first body pays its start. It is replaced only after a timeout or a failure.
const parser = createParser(() => new Worker(new URL('./markdown.worker.ts', import.meta.url), { type: 'module' }))

// Pages with a detail panel start the worker while the browser is idle, so the first panel opens at once.
export function usePrefetchMarkdown() {
  useEffect(() => {
    const idle = window.requestIdleCallback ?? ((run: () => void) => setTimeout(run, 1)) // Safari has none.
    idle(() => parser.warm())
  }, [])
}

type Components = { [Key in keyof JSX.IntrinsicElements]?: ComponentType<JSX.IntrinsicElements[Key] & { node?: Hast }> | keyof JSX.IntrinsicElements }
const idPrefix = 'user-content-' // Footnote links get the sanitizer's id prefix in `a` below, as GitHub does.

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
