import { toJsxRuntime } from 'hast-util-to-jsx-runtime'
import { type ComponentProps, type ComponentType, type JSX, type ReactNode, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { Fragment, jsx, jsxs } from 'react/jsx-runtime'
import type { MermaidConfig } from 'mermaid'
import { Link } from 'react-router'
import { highlightStyle } from './Code'
import { Button, ReadingHeading, readingStyle } from './ui'
import type { DiffLine } from './highlight'
import type { Hast } from './markdownParse'
import { textWorker, useAgentMarkdown, useTextWorker } from './textWorker'

// Untrusted markdown (PR, issue, comment and ticket bodies, markdown files) the way GitHub shows it.
// `repo` (owner/name) is the GitHub repository the text belongs to: it links @user, #123, owner/repo#123
// and commit shas, and resolves relative links and images. `event` is the activity event the text comes
// from: images on auth-gated hosts load through its image proxy. `itemUrl` is the original page.
export type MarkdownProps = {
  text: string; repo?: string; event?: number | string; itemUrl?: string; agent?: boolean; streaming?: boolean
  // Called after a parsed body is in the DOM: the parse lands later than the text.
  onRender?: () => void
}

// The parse runs in the text worker with a deadline (see textWorker.ts); a body it cannot finish shows as text.
export function Markdown({ text, repo, event, itemUrl, agent, streaming = false, onRender }: MarkdownProps) {
  const documentTree = useTextWorker<Hast>(agent ? undefined : (done) => textWorker.parse(text, { repo, event }, done), text, repo, event, agent)
  const transcriptTree = useAgentMarkdown(agent ? text : undefined, streaming)
  const tree = agent ? transcriptTree : documentTree
  const content = useMemo(() => tree && renderTree(tree, { itemUrl, agent }), [tree, itemUrl, agent])
  useLayoutEffect(() => { if (tree !== undefined) onRender?.() }, [tree, onRender])
  // One wrapper in every state, so the body never remounts (an opened <details> stays open).
  return <div className={`${proseStyle} ${agent ? '[&>:first-child]:mt-0! [&>:last-child]:mb-0!' : 'mt-[1.25rem] [.comment_&]:mt-[.4rem] [.tasks-preview_&]:mt-[.75rem] [.preview_&]:mt-0'}`} aria-busy={agent ? undefined : tree === undefined}>
    {!agent && tree === undefined && <p className="text-muted markdown-loading m-0! transition-[visibility] transition-discrete duration-0 delay-300 starting:invisible">loading…</p>}
    {agent && tree !== undefined && !tree?.children?.length ? <p className="agent-markdown-plain whitespace-pre-wrap!">{text}</p> : tree === null ? <><p className="text-muted">cannot render this text right now; showing it as text.</p><CodeBlock className={`markdown-plain mb-3 ${previewBounds}`} label="plain text">{text}</CodeBlock></> : content}
  </div>
}

const proseStyle = `markdown relative min-w-0 ${readingStyle}
  [&_:is(p,ul,ol)]:max-w-reading [&_:is(p,ul,ol)]:m-[0_0_.75rem] [&_p]:whitespace-pre-line
  [&_:not(pre)>code]:border [&_:not(pre)>code]:border-code-line [&_:not(pre)>code]:bg-code-bg [&_:not(pre)>code]:text-code-fg [&_:not(pre)>code]:px-[.35em] [&_:not(pre)>code]:py-[.05em] [&_:not(pre)>code]:text-[.86em]
  [&_:is(ul,ol)]:pl-[1.5rem] [&_li>_:is(ul,ol)]:m-[.15rem_0_0] [&_li+li]:mt-[.15rem]
  [&_.contains-task-list]:list-none [&_.contains-task-list]:pl-[.25rem]
  [&_.task-list-item_input]:m-[0_.4rem_0_0] [&_.task-list-item_input]:align-[-.1em]
  [&_section.footnotes]:m-[0_0_.75rem] [&_section.footnotes]:border-t [&_section.footnotes]:border-t-line-soft
  [&_section.footnotes]:pt-[.5rem] [&_section.footnotes]:text-[.9em] [&_section.footnotes]:text-muted`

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
  if (src && !failed) return <img className="max-w-full h-auto rounded-control align-middle" src={src} alt={alt ?? ''} title={title} width={width} height={height} loading="lazy" onError={() => setFailed(true)} />
  const href = node?.host === 'linear' && itemUrl ? itemUrl : node?.link
  return <span className="image-fallback text-muted">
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
  const source = useRef<HTMLPreElement>(null)
  useLayoutEffect(() => {
    // A hidden body (the closed "show the current ticket" in a conflict) leaves the slots to the visible ones.
    const claimed = auto && autoSlots > 0 && (source.current?.checkVisibility?.() ?? true)
    setSlot(claimed)
    if (!claimed) return
    autoSlots--
    return () => { autoSlots++ }
  }, [auto])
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
      // Mermaid lays out in a scratch element; in the body it would make the page scroll for a few frames, and the
      // page scrollbar would narrow the whole app. A fixed, clipped, hidden host keeps the scratch out of the page.
      const host = document.body.appendChild(document.createElement('div'))
      host.style.cssText = 'position:fixed;top:0;left:0;right:0;height:0;overflow:hidden;visibility:hidden;pointer-events:none'
      let drawn
      try { drawn = await mermaid.render(`mermaid-${++mermaidCount}`, code, host) } finally { host.remove() }
      if (live) setSvg(drawn.svg)
    }).catch(() => live && setFailed(true))
    return () => { live = false }
  }, [code, draw])
  if (svg) return <div className="mermaid m-[0_0_.75rem] [&_svg]:block [&_svg]:max-w-full! [&_svg]:h-auto [&_svg]:mx-auto" tabIndex={0}>
    <div role="img" aria-label="mermaid diagram" dangerouslySetInnerHTML={{ __html: svg }} />
  </div>
  return <>
    {!draw && <p className="text-muted">diagram not drawn; showing its source. <button type="button" className="min-h-target-coarse bg-transparent px-[.35rem] py-3 text-muted [font:inherit] underline decoration-line-strong underline-offset-[.2em] cursor-pointer touch-manipulation hover:enabled:text-fg hover:enabled:decoration-current active:enabled:text-fg disabled:no-underline disabled:cursor-progress" onClick={() => setAsked(true)}>draw diagram</button></p>}
    <CodeBlock ref={source}><code>{code}</code></CodeBlock>
    {failed && <p className="text-muted">cannot draw this mermaid diagram; showing its source.</p>}
  </>
}

// Dense tables fold each logical row into a grid when columns would be too narrow to read.
// Keep native table elements, order and headers; the container is the detail panel, not the viewport.
export function ContentTable({ className = '', stickyHead, ...props }: ComponentProps<'table'> & { stickyHead?: boolean }) {
  return <div className="@container min-w-0 [--wide-table:initial]">
    <table {...props} className={`w-full table-fixed border-collapse font-mono text-[13.5px]/[1.45]
      [&>:is(thead,tbody,tfoot)>tr>:is(th,td)]:wrap-anywhere [&>:is(thead,tbody,tfoot)>tr>:is(th,td)]:align-top
      [&>:is(thead,tbody,tfoot)>tr>:is(th,td)]:px-[min(1.5%,.75rem)] [&>:is(thead,tbody,tfoot)>tr>:is(th,td)]:py-[.55rem]
      [&>thead>tr>th]:bg-toolbar [&>thead>tr>th]:[font:inherit] [&>thead>tr>th]:font-medium
      [&>tbody>tr:nth-child(even)]:bg-stripe [&_:is(th,td)]:text-left
      ${stickyHead ? '[&>thead]:top-0 [&>thead]:z-1 [&>thead]:[position:var(--table-head,sticky)]' : ''}
      [--table-head:sticky] [--wide-row:table-row]
      @max-[40rem]:has-[>*>tr>:nth-child(7)]:[--wide-table:block] @max-[65rem]:has-[>*>tr>:nth-child(13)]:[--wide-table:block] has-[>*>tr>:nth-child(21)]:[--wide-table:block]
      [display:var(--wide-table,table)] [&>*]:[display:var(--wide-table,revert-layer)]
      @max-[40rem]:has-[>*>tr>:nth-child(7)]:[--wide-row:grid] @max-[65rem]:has-[>*>tr>:nth-child(13)]:[--wide-row:grid] has-[>*>tr>:nth-child(21)]:[--wide-row:grid]
      @max-[40rem]:has-[>*>tr>:nth-child(7)]:[--table-head:static] @max-[65rem]:has-[>*>tr>:nth-child(13)]:[--table-head:static] has-[>*>tr>:nth-child(21)]:[--table-head:static]
      [&>*>tr]:[display:var(--wide-row)] [&>*>tr]:grid-cols-[repeat(auto-fill,minmax(min(100%,5rem),1fr))] ${className}`} />
  </div>
}

export const codeSurface = 'min-w-0 wrap-anywhere border border-code-line bg-code-bg text-code-fg font-mono text-[12px]/[18px] [tab-size:4]'
const codeBar = 'min-w-0 border-b border-code-line bg-code-bar px-[.8rem] py-1.5 text-[12px]/[18px] wrap-anywhere'

// Keep code keyboard-focusable for selection; previews may bound its height, never its lines.
export function CodeBlock({ children, className = '', bounded, label = 'code block', role, ref }: Pick<ComponentProps<'pre'>, 'role' | 'ref'> & {
  children: ReactNode; className?: string; bounded?: boolean; label?: string
}) {
  return <pre className={`${codeSurface} ${bounded ? 'max-h-[70vh] overflow-y-auto' : ''} m-0 whitespace-pre-wrap px-[.8rem] py-[.6rem] [&_code]:text-[1em] ${className}`} ref={ref} tabIndex={0} role={role} aria-label={label}>{children}</pre>
}

const codeDim = 'text-[color:color-mix(in_srgb,var(--color-code-dim),var(--color-code-fg)_32%)]'
const codeAdded = 'text-[color:color-mix(in_srgb,var(--color-code-added),var(--color-code-fg)_18%)]'

export function DiffBlock({ patch, language, label }: { patch: string; language?: string; label: string }) {
  const lines = useTextWorker<DiffLine[]>((done) => textWorker.diff(patch, language, done), patch, language)
  const tone = {
    add: `${codeAdded} bg-[color-mix(in_srgb,var(--color-code-added)_14%,transparent)]`,
    del: 'text-code-deleted bg-[color-mix(in_srgb,var(--color-code-deleted)_14%,transparent)]',
    hunk: codeDim,
    context: '',
  }
  return <CodeBlock className="diff px-0! [&>code>span]:block [&>code>span]:px-[.8rem]" label={label}>
    <code>{lines ? lines.map(({ kind, text, html }, index) => <span key={index} className={tone[kind ?? 'context']}>{html ? <>{text[0]}<span className={highlightStyle} dangerouslySetInnerHTML={{ __html: html }} /></> : text || ' '}</span>) : <span>{patch}</span>}</code>
  </CodeBlock>
}

export function Terminal({ lines }: { lines: readonly { text: string; kind?: 'prompt' | 'output' | 'good' | 'bad' }[] }) {
  const tone = { prompt: 'text-code-prompt', output: codeDim, good: codeAdded, bad: 'text-code-deleted' }
  return <CodeBlock label="terminal output" className="text-[13.5px]/[1.6]!"><code>{lines.map(({ text, kind = 'output' }, index) => <span key={index} className={tone[kind]}>{index > 0 && '\n'}{text}</span>)}</code></CodeBlock>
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
  return <span className="agent-copy inline-flex items-center text-[12px] text-muted">
    <Button className="ghost min-w-target-pointer" aria-label={label} onClick={() => void copy()}>Copy</Button>
    <span className="agent-copy-status wrap-anywhere" role="status">{status}</span>
  </span>
}

const previewBounds = '[.preview_&]:max-h-[70vh] [.preview_&]:overflow-y-auto'

function renderSourceCode(source: string, { properties, html }: Hast, agent?: boolean) {
  const language = (properties?.className as string[] | undefined)?.find(name => name.startsWith('language-'))?.slice(9)
  const bar = !!language || agent
  const block = <CodeBlock className={`${previewBounds} ${bar ? 'border-0!' : 'mb-3!'} ${agent ? 'text-[12.5px]/[1.55]!' : ''}`}>{html ? <code className={highlightStyle} dangerouslySetInnerHTML={{ __html: html }} /> : <code>{source}</code>}</CodeBlock>
  if (!bar) return block
  return <div className={`${agent ? 'agent-code' : ''} mb-3 min-w-0 border border-code-line`}>
    <div className={`${codeBar} ${agent ? 'agent-code-bar flex items-center justify-between gap-2 py-0! pr-1!' : ''}`}><span className="min-w-0">{language || 'code'}</span>{agent && <MarkdownCopy source={source} label="Copy code" />}</div>
    {block}
  </div>
}

// The runtime sends the HAST node to all mapped components; do not forward it to DOM.
function domProps<T extends { node?: Hast }>({ node, ...props }: T) {
  void node
  return props
}

function makeComponents({ itemUrl, agent }: Context): Components {
  return {
    // Headings sit under the page's own h1 and the panel's h2.
    h1: (props) => <ReadingHeading as="h3" {...domProps(props)} />,
    h2: (props) => <ReadingHeading as="h4" {...domProps(props)} />,
    h3: (props) => <ReadingHeading as="h5" {...domProps(props)} />,
    h4: (props) => <ReadingHeading as="h6" {...domProps(props)} />,
    h5: (props) => <ReadingHeading as="h6" {...domProps(props)} />,
    h6: (props) => <ReadingHeading as="h6" {...domProps(props)} />,
    // The worker resolved every href, or removed it.
    a({ href, children, ...rest }) {
      const props = { ...rest, node: undefined, ...(agent && { className: `${rest.className ?? ''} text-inherit underline decoration-muted underline-offset-[.18em]` }) } // The hast node is not an attribute.
      if (!href) return <>{children}</>
      if (agent && href[0] === '/') return <Link to={href} {...props}>{children}</Link>
      return href[0] === '#' ? <a href={href} {...props}>{children}</a> : <a href={href} target="_blank" rel="noreferrer noopener" {...props}>{children}</a>
    },
    img: ({ src, alt, title, width, height, node }) => agent ? (alt || 'image') : <Image src={typeof src === 'string' ? src : undefined} alt={alt} title={title} width={width} height={height} node={node} itemUrl={itemUrl} />,
    table: (props) => <ContentTable {...domProps(props)} className="mb-3" />,
    blockquote: (props) => <blockquote {...domProps(props)} className="my-5 max-w-reading border-l-2 border-line-strong bg-stripe px-4 py-[.7rem] text-muted [&>:last-child]:mb-0" />,
    hr: (props) => <hr {...domProps(props)} className="m-[0_0_.75rem] h-0 border-0 border-t border-t-line-strong" />,
    details: (props) => <details {...domProps(props)} className="mb-3 border border-line-strong px-[.7rem] py-[.4rem] open:[&>summary]:mb-2" />,
    summary: (props) => <summary {...domProps(props)} className="cursor-pointer font-medium" />,
    del: (props) => <del {...domProps(props)} className="text-muted" />,
    pre({ node, children }) {
      const code = node?.children?.[0]
      if (code?.source === undefined) return <CodeBlock className={`mb-3 ${previewBounds}`}>{children}</CodeBlock>
      if (!agent && code.mermaid) return <Mermaid code={code.source} auto={code.mermaid === 'draw'} />
      return renderSourceCode(code.source, code, agent)
    },
  }
}
