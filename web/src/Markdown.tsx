import { toJsxRuntime } from 'hast-util-to-jsx-runtime'
import { type ComponentType, type JSX, type ReactNode, type Ref, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { Fragment, jsx, jsxs } from 'react/jsx-runtime'
import type { MermaidConfig } from 'mermaid'
import { Link } from 'react-router'
import { highlightStyle } from './Code'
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
  if (agent) return <div className={`${proseStyle} ${inlineCode} [&_:not(pre)>code]:border [&_:not(pre)>code]:border-line-soft [&_:not(pre)>code]:bg-canvas [&_:not(pre)>code]:px-[.35em] [&_:not(pre)>code]:text-[.86em] font-sans text-[15px]/[24px] wrap-anywhere [&>:first-child]:mt-0! [&>:last-child]:mb-0! [&_p]:text-pretty`}>{tree?.children?.length ? content : <p className="agent-markdown-plain whitespace-pre-wrap">{text}</p>}</div>
  // One wrapper in every state, so the body never remounts (an opened <details> stays open).
  return <div className={`${proseStyle} ${inlineCode} mt-[1.25rem] [.comment_&]:mt-[.4rem] [.tasks-preview_&]:mt-[.75rem] [.preview_&]:mt-0 [&_:not(pre)>code]:bg-line-soft [&_:not(pre)>code]:px-[.3em]`} aria-busy={tree === undefined}>
    {tree === undefined && <p className="text-muted markdown-loading m-0! transition-[visibility] transition-discrete duration-0 delay-300 starting:invisible">loading…</p>}
    {tree === null ? <><p className="text-muted">cannot render this text right now; showing it as text.</p><pre className={`markdown-plain ${blockStyle} m-[0_0_.75rem] whitespace-pre-wrap [.preview_&]:whitespace-pre [.preview_&]:wrap-normal`}>{text}</pre></> : content}
  </div>
}

// The local layers move with the content; the stationary layers show the remaining scroll range.
const scrollEdges = `[--edge-shadow:rgb(0_0_0_/_0.25)] dark:[--edge-shadow:rgb(255_255_255_/_0.16)]
  [background:linear-gradient(to_right,var(--color-canvas)_30%,transparent)_left/2rem_100%_no-repeat_local,linear-gradient(to_left,var(--color-canvas)_30%,transparent)_right/2rem_100%_no-repeat_local,radial-gradient(farthest-side_at_0_50%,var(--edge-shadow),transparent)_left/1rem_100%_no-repeat_scroll,radial-gradient(farthest-side_at_100%_50%,var(--edge-shadow),transparent)_right/1rem_100%_no-repeat_scroll]`

const proseStyle = `markdown relative wrap-break-word
  [&_:is(p,ul,ol,blockquote)]:m-[0_0_.75rem] [&_p]:whitespace-pre-line
  [&_:is(p,li)]:font-sans [&_:is(p,li)]:text-[15px]/[24px]
  [&_blockquote]:border-l-2 [&_blockquote]:border-l-line-strong [&_blockquote]:pl-[1rem] [&_blockquote]:text-muted
  [&_:is(ul,ol)]:pl-[1.5rem] [&_li>_:is(ul,ol)]:m-[.15rem_0_0] [&_li+li]:mt-[.15rem]
  [&_.contains-task-list]:list-none [&_.contains-task-list]:pl-[.25rem]
  [&_.task-list-item_input]:m-[0_.4rem_0_0] [&_.task-list-item_input]:align-[-.1em]
  [&_section.footnotes]:m-[0_0_.75rem] [&_section.footnotes]:border-t [&_section.footnotes]:border-t-line-soft
  [&_section.footnotes]:pt-[.5rem] [&_section.footnotes]:text-[.9em] [&_section.footnotes]:text-muted`

const inlineCode = '[&_:not(pre)>code]:rounded-control [&_:not(pre)>code]:py-[.05em]'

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
  if (svg) return <div ref={box} className={`mermaid m-[0_0_.75rem] overflow-x-auto ${scrollEdges} [&_svg]:block [&_svg]:max-w-full [&_svg]:h-auto [&_svg]:mx-auto`} tabIndex={0}>
    <div role="img" aria-label="mermaid diagram" dangerouslySetInnerHTML={{ __html: svg }} />
  </div>
  return <>
    {!draw && <p className="text-muted">diagram not drawn; showing its source. <button type="button" className="min-h-target-coarse -mx-[.35rem] -my-3 border-0 bg-transparent px-[.35rem] py-3 text-muted [font:inherit] underline decoration-line-strong underline-offset-[.2em] cursor-pointer touch-manipulation hover:enabled:text-fg hover:enabled:decoration-current active:enabled:text-fg disabled:no-underline disabled:cursor-progress" onClick={() => setAsked(true)}>draw diagram</button></p>}
    <CodeBlock ref={source}><code>{code}</code></CodeBlock>
    {failed && <p className="text-muted">cannot draw this mermaid diagram; showing its source.</p>}
  </>
}

// A code block scrolls on its own: focusable (a click in it focuses it, as Tab does), so arrow keys scroll it
// natively and the list leaves them to it (ListDetail's listSkips).
const blockStyle = 'overflow-x-auto rounded-control border border-line-soft px-[.8rem] py-[.6rem] font-mono text-[12px]/[18px] [tab-size:4] [.preview_&]:max-h-[70vh] [.preview_&]:overflow-auto [.preview_&]:px-[12px] [.preview_&]:py-[10px]'

function CodeBlock({ children, ref, agent }: { children: ReactNode; ref?: Ref<HTMLPreElement>; agent?: boolean }) {
  return <pre className={`${blockStyle} whitespace-pre [&_code]:text-[1em] [.preview_&]:wrap-normal ${agent ? 'm-0 border-0! bg-transparent text-[12.5px]/[1.55]!' : 'm-[0_0_.75rem]'}`} ref={ref} tabIndex={0} aria-label="code block">{children}</pre>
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

// The runtime sends the HAST node to all mapped components; do not forward it to DOM.
function domProps<T extends { node?: Hast }>({ node, ...props }: T) {
  void node
  return props
}

function makeComponents({ itemUrl, agent }: Context): Components {
  return {
    // Headings sit under the page's own h1 and the panel's h2.
    h1: (props) => <h3 {...domProps(props)} className={`${props.className ?? ''} ${agent ? 'm-[18px_0_6px] text-[17px]/[1.35] tracking-[-.015em] text-balance' : 'm-[1.25rem_0_.4rem] text-[1.15em]'}`} />,
    h2: (props) => <h4 {...domProps(props)} className={`${props.className ?? ''} ${agent ? 'm-[18px_0_6px] text-[14.5px]/[1.4] text-balance' : 'm-[1.25rem_0_.4rem] text-[1.05em]'}`} />,
    h3: (props) => <h5 {...domProps(props)} className={`${props.className ?? ''} m-[1.25rem_0_.4rem] text-[1em]`} />,
    h4: (props) => <h6 {...domProps(props)} className={`${props.className ?? ''} m-[1.25rem_0_.4rem] text-[1em]`} />,
    h5: (props) => <h6 {...domProps(props)} className={`${props.className ?? ''} m-[1.25rem_0_.4rem] text-[1em]`} />,
    h6: (props) => <h6 {...domProps(props)} className={`${props.className ?? ''} m-[1.25rem_0_.4rem] text-[1em]`} />,
    // The worker resolved every href, or removed it.
    a({ href, children, ...rest }) {
      const props = { ...rest, node: undefined, ...(agent && { className: `${rest.className ?? ''} text-inherit underline decoration-muted underline-offset-[.18em]` }) } // The hast node is not an attribute.
      if (!href) return <>{children}</>
      if (agent && href[0] === '/') return <Link to={href} {...props}>{children}</Link>
      return href[0] === '#' ? <a href={href} {...props}>{children}</a> : <a href={href} target="_blank" rel="noreferrer noopener" {...props}>{children}</a>
    },
    img: ({ src, alt, title, width, height, node }) => agent ? (alt || 'image') : <Image src={typeof src === 'string' ? src : undefined} alt={alt} title={title} width={width} height={height} node={node} itemUrl={itemUrl} />,
    table: agent ? ({ children }) => <div className={`agent-table mb-[.75rem] overflow-x-auto ${scrollEdges}`} tabIndex={0} role="region" aria-label="table"><table className="m-0 w-full border-collapse text-[13.5px]/[1.45]">{children}</table></div>
      : (props) => <table {...domProps(props)} className={`block w-max max-w-full m-[0_0_.75rem] overflow-x-auto border-collapse text-[.92em] ${scrollEdges}`} />,
    th: (props) => <th {...domProps(props)} className={`px-[.7rem] py-[.3rem] align-top font-medium text-left border-line-soft [.preview_&]:sticky [.preview_&]:top-0 [.preview_&]:whitespace-pre-wrap ${agent ? 'border-b bg-transparent' : 'border bg-canvas'}`} />,
    td: (props) => <td {...domProps(props)} className={`px-[.7rem] py-[.3rem] align-top border-line-soft [.preview_&]:text-left [.preview_&]:whitespace-pre-wrap ${agent ? 'border-b' : 'border'}`} />,
    hr: (props) => <hr {...domProps(props)} className="m-[0_0_.75rem] h-0 border-0 border-t border-t-line-strong" />,
    details: (props) => <details {...domProps(props)} className="m-[0_0_.75rem] px-[.7rem] py-[.4rem] border border-line-soft rounded-control open:[&>summary]:mb-[.5rem]" />,
    summary: (props) => <summary {...domProps(props)} className="cursor-pointer font-medium" />,
    kbd: (props) => <kbd {...domProps(props)} className="px-[.35em] py-[.05em] border border-b-2 border-line-strong rounded-control text-[.85em]" />,
    del: (props) => <del {...domProps(props)} className="text-muted" />,
    pre({ node, children }) {
      const code = (node as Hast | undefined)?.children?.[0]
      if (code?.source === undefined) return <CodeBlock>{children}</CodeBlock>
      if (!agent && code.mermaid) return <Mermaid code={code.source} auto={code.mermaid === 'draw'} />
      const block = <CodeBlock agent={agent}>{code.html ? <code className={highlightStyle} dangerouslySetInnerHTML={{ __html: code.html }} /> : <code>{code.source}</code>}</CodeBlock>
      if (!agent) return block
      const language = (code.properties?.className as string[] | undefined)?.find(name => name.startsWith('language-'))?.slice(9)
      return <div className="agent-code mb-[.75rem] border border-line-soft rounded-float bg-canvas">
        <div className="agent-code-bar flex items-center justify-between gap-[8px] pl-[10px] pr-[4px] border-b border-b-line-soft text-muted text-[12px] wrap-anywhere"><span>{language || 'code'}</span><MarkdownCopy source={code.source} label="Copy code" /></div>
        {block}
      </div>
    },
  }
}
