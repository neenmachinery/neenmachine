import { toJsxRuntime } from 'hast-util-to-jsx-runtime'
import { type ComponentType, type JSX, type ReactNode, type Ref, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { Fragment, jsx, jsxs } from 'react/jsx-runtime'
import type { MermaidConfig } from 'mermaid'
import { Link } from 'react-router'
import { Button } from './ui'
import type { Hast } from './markdownParse'
import { textWorker, useAgentMarkdown, useTextWorker } from './textWorker'

// Untrusted markdown (PR, issue, comment and ticket bodies, markdown files) the way GitHub shows it.
// `repo` (owner/name) is the GitHub repository the text belongs to: it links @user, #123, owner/repo#123
// and commit shas, and resolves relative links and images. `event` is the activity event the text comes
// from: images on auth-gated hosts load through its image proxy. `itemUrl` is the original page.
export type MarkdownProps = { text: string; repo?: string; event?: number | string; itemUrl?: string; agent?: boolean; streaming?: boolean }

// The parse runs in the text worker with a deadline (see textWorker.ts); a body it cannot finish shows as text.
export function Markdown({ text, repo, event, itemUrl, agent, streaming = false }: MarkdownProps) {
  const documentTree = useTextWorker<Hast>(agent ? undefined : (done) => textWorker.parse(text, { repo, event }, done), text, repo, event, agent)
  const transcriptTree = useAgentMarkdown(agent ? text : undefined, streaming)
  const tree = agent ? transcriptTree : documentTree
  const content = useMemo(() => tree && renderTree(tree, { itemUrl, agent }), [tree, itemUrl, agent])
  if (agent) return <div className="markdown">{tree?.children?.length ? content : <p className="agent-markdown-plain">{text}</p>}</div>
  // One wrapper in every state, so the body never remounts (an opened <details> stays open).
  return <div className="markdown" aria-busy={tree === undefined}>
    {tree === undefined && <p className="muted markdown-loading">loading…</p>}
    {tree === null ? <><p className="muted">cannot render this text right now; showing it as text.</p><pre className="markdown-plain">{text}</pre></> : content}
  </div>
}

type Context = { itemUrl?: string; agent?: boolean }

// The sanitized tree as React elements with this page's components (what react-markdown does inside).
// The worker has already decided everything that reads the text (see markdownParse.ts).
export function renderTree(tree: Hast, context: Context) {
  const components = makeComponents(context) as never
  return toJsxRuntime(tree as never, { Fragment, jsx, jsxs, components, ignoreInvalidStyle: true, passKeys: true, passNode: true })
}

type Components = { [Key in keyof JSX.IntrinsicElements]?: ComponentType<JSX.IntrinsicElements[Key] & { node?: Hast }> | keyof JSX.IntrinsicElements }

// An image inline; when it cannot load (an auth-gated host without the proxy, a private repo), its alt
// text and a link to where it can be seen.
function Image({ src, alt, title, width, height, node, itemUrl }: { src?: string; alt?: string; title?: string; width?: string | number; height?: string | number; node?: Hast; itemUrl?: string }) {
  const [failed, setFailed] = useState(false)
  useEffect(() => setFailed(false), [src])
  if (src && !failed) return <img src={src} alt={alt ?? ''} title={title} width={width} height={height} loading="lazy" onError={() => setFailed(true)} />
  const href = node?.host === 'linear' && itemUrl ? itemUrl : node?.link
  return <span className="image-fallback">
    {alt || 'image'}{href && <> · <a href={href} target="_blank" rel="noreferrer noopener">{node?.host ? `open on ${node.host}` : 'open image'}</a></>}
  </span>
}

// Diagram source is untrusted, and a `%%{init}%%` directive or `config:` frontmatter can change mermaid's
// config. Locking these keys (on top of mermaid's own secure list) keeps that text from adding CSS to the page
// (themeCSS can load remote urls) or changing the theme; a failed draw also removes its scratch node from <body>.
export const mermaidConfig = (dark: boolean): MermaidConfig => ({
  startOnLoad: false, securityLevel: 'strict', theme: dark ? 'dark' : 'neutral', fontFamily: 'inherit',
  suppressErrorRendering: true, secure: ['themeCSS', 'themeVariables', 'fontFamily', 'altFontFamily'],
})

let mermaidCount = 0
let mermaidQueue: Promise<unknown> = Promise.resolve()
// Auto-draws left on the page. A panel can hold several bodies (a Linear issue has six), so the worker's
// two per body would add up (12 diagrams, ~23 s); a diagram gives its slot back when it leaves the page.
let autoSlots = 2
// Labels stay readable: a wide diagram shrinks to at most this scale of its natural size, then scrolls.
const minScale = 0.75

// A mermaid diagram as SVG. Mermaid parses and lays out on the main thread (it needs the DOM) and its cost
// grows faster than the source, so the worker lets only the first two diagrams of a body (each at most
// 2 000 characters) draw by themselves, and of those only the first two on the page do; the others show
// their source and draw when asked. Mermaid loads only when a diagram is on the page; strict security
// sanitizes labels and turns off click handlers.
// Diagrams draw one at a time (mermaid keeps global state), with a yield to the browser before each.
function Mermaid({ code, auto }: { code: string; auto: boolean }) {
  const [svg, setSvg] = useState<string>()
  const [failed, setFailed] = useState(false)
  const [asked, setAsked] = useState(false)
  // Starts as the worker said (so the first paint has no button flash); a page out of slots takes it back before paint.
  const [slot, setSlot] = useState(auto)
  const box = useRef<HTMLDivElement>(null)
  const source = useRef<HTMLPreElement>(null)
  useLayoutEffect(() => {
    // A hidden body (the closed "show the current ticket" in a conflict) leaves the slots to the visible ones.
    const claimed = auto && autoSlots > 0 && (source.current?.checkVisibility?.() ?? true)
    setSlot(claimed)
    if (!claimed) return
    autoSlots--
    return () => { autoSlots++ }
  }, [auto])
  useLayoutEffect(() => {
    const drawn = box.current?.querySelector('svg')
    if (drawn) drawn.style.minWidth = `${Math.round(drawn.viewBox.baseVal.width * minScale)}px`
  }, [svg])
  const draw = slot || asked
  useEffect(() => {
    if (!draw) return
    let live = true
    const dark = window.matchMedia('(prefers-color-scheme: dark)').matches
    mermaidQueue = mermaidQueue.then(async () => {
      await new Promise((resolve) => setTimeout(resolve))
      if (!live) return
      const { default: mermaid } = await import('mermaid')
      mermaid.initialize(mermaidConfig(dark))
      await mermaid.parse(code)
      const drawn = await mermaid.render(`mermaid-${++mermaidCount}`, code)
      if (live) setSvg(drawn.svg)
    }).catch(() => live && setFailed(true))
    return () => { live = false }
  }, [code, draw])
  // A wide diagram scrolls in its box, focusable like a code block so arrow keys scroll it.
  if (svg) return <div ref={box} className="mermaid" tabIndex={0}>
    <div role="img" aria-label="mermaid diagram" dangerouslySetInnerHTML={{ __html: svg }} />
  </div>
  return <>
    {!draw && <p className="muted">diagram not drawn; showing its source. <button type="button" className="text-action" onClick={() => setAsked(true)}>draw diagram</button></p>}
    <CodeBlock ref={source}><code>{code}</code></CodeBlock>
    {failed && <p className="muted">cannot draw this mermaid diagram; showing its source.</p>}
  </>
}

// A code block scrolls on its own: focusable (a click in it focuses it, as Tab does), so arrow keys scroll it
// natively and the list leaves them to it (ListDetail's listSkips).
function CodeBlock({ children, ref }: { children: ReactNode; ref?: Ref<HTMLPreElement> }) {
  return <pre ref={ref} tabIndex={0} aria-label="code block">{children}</pre>
}

export function MarkdownCopy({ source, label }: { source: string; label: string }) {
  const [status, setStatus] = useState('')
  const timer = useRef<ReturnType<typeof setTimeout>>(undefined)
  useEffect(() => () => clearTimeout(timer.current), [])
  async function copy() {
    clearTimeout(timer.current)
    setStatus('')
    try {
      await navigator.clipboard.writeText(source)
      setStatus('Copied')
    } catch {
      setStatus('Could not copy. Select the text and copy it.')
    }
    timer.current = setTimeout(() => setStatus(''), 2500)
  }
  return <span className="agent-copy">
    <Button className="ghost" aria-label={label} onClick={() => void copy()}>Copy</Button>
    <span className="agent-copy-status" role="status">{status}</span>
  </span>
}

function makeComponents({ itemUrl, agent }: Context): Components {
  return {
    // Headings sit under the page's own h1 and the panel's h2.
    h1: 'h3', h2: 'h4', h3: 'h5', h4: 'h6', h5: 'h6',
    // The worker resolved every href, or removed it.
    a({ href, children, ...rest }) {
      const props = { ...rest, node: undefined } // The hast node is not an attribute.
      if (!href) return <>{children}</>
      if (agent && href[0] === '/') return <Link to={href} {...props}>{children}</Link>
      return href[0] === '#' ? <a href={href} {...props}>{children}</a> : <a href={href} target="_blank" rel="noreferrer noopener" {...props}>{children}</a>
    },
    img: ({ src, alt, title, width, height, node }) => agent ? (alt || 'image') : <Image src={typeof src === 'string' ? src : undefined} alt={alt} title={title} width={width} height={height} node={node} itemUrl={itemUrl} />,
    table: agent ? ({ children }) => <div className="agent-table" tabIndex={0} role="region" aria-label="table"><table>{children}</table></div> : 'table',
    pre({ node, children }) {
      const code = (node as Hast | undefined)?.children?.[0]
      if (code?.source === undefined) return <CodeBlock>{children}</CodeBlock>
      if (!agent && code.mermaid) return <Mermaid code={code.source} auto={code.mermaid === 'draw'} />
      const block = <CodeBlock>{code.html ? <code className="hljs" dangerouslySetInnerHTML={{ __html: code.html }} /> : <code>{code.source}</code>}</CodeBlock>
      if (!agent) return block
      const language = (code.properties?.className as string[] | undefined)?.find(name => name.startsWith('language-'))?.slice(9)
      return <div className="agent-code">
        <div className="agent-code-bar"><span>{language || 'code'}</span><MarkdownCopy source={code.source} label="Copy code" /></div>
        {block}
      </div>
    },
  }
}
