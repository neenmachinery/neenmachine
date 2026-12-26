import { createContext, type KeyboardEvent as ReactKeyboardEvent, type ReactNode, type RefObject, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react'
import { Link } from 'react-router'
import { ResizeHandle } from './AppShell'
import { Dialog } from './Dialog'
import { lazyRoute } from './intentPrefetch'
import { SkeletonBody } from './Skeleton'
import { Button, composing, focusLanding, Glyph, holdsFocus, Icon, IconButton, iconButtonStyle, Note } from './ui'

// The agent pages stay out of the entry chunk. Once loaded (or prefetched on the dock button's intent), the dock
// renders them at once, so a prefetched open keeps its first-frame composer focus.
type AgentPages = typeof import('./pages/AgentMain')
let agentPages: AgentPages | undefined
const agentMain = lazyRoute(() => import('./pages/AgentMain').then((module) => agentPages = module))
export const prefetchAgentDock = agentMain.observe

export const PreviewDockSlot = createContext<((node: HTMLDivElement | null) => void) | null>(null)

const panelQuery = () => window.matchMedia('(min-width: 1101px) and (pointer: fine)')
function subscribe(change: () => void) {
  const media = panelQuery()
  media.addEventListener('change', change)
  return () => media.removeEventListener('change', change)
}
export const useAgentPanel = () => useSyncExternalStore(subscribe, () => panelQuery().matches)

const nativeStop = 'a[href], button, input, textarea, select, details > summary:first-of-type'
function tabbable(root: HTMLElement) {
  return [...root.querySelectorAll<HTMLElement>(`${nativeStop}, [tabindex]`)].filter((el) => {
    if (el.matches(':disabled, input[type="hidden"], [data-dialog-edge]') || el.closest('[hidden], [inert]')) return false
    const attr = el.getAttribute('tabindex')
    if (attr !== null ? Number(attr) < 0 : !el.matches(nativeStop)) return false
    return el.getClientRects().length > 0 && getComputedStyle(el).visibility === 'visible'
  })
}

function DockMain({ fieldRef, dockControls, opener }: { fieldRef: RefObject<HTMLTextAreaElement | null>; dockControls: ReactNode; opener: () => HTMLElement | null }) {
  const [pages, setPages] = useState(agentPages)
  const [failed, setFailed] = useState(false)
  useEffect(() => {
    if (pages || failed) return
    let live = true
    agentMain.load().then((module) => { if (live) setPages(module) }, () => { if (live) setFailed(true) })
    return () => { live = false }
  }, [pages, failed])
  // A late load moves focus to the composer, as the open would have, unless the reader has moved on.
  const late = useRef(!pages)
  useLayoutEffect(() => {
    if (!pages || !late.current) return
    late.current = false
    const held = document.activeElement
    const host = fieldRef.current?.closest('#agent-dock, [role="dialog"]')
    if (!held || held === document.body || held === opener() || host?.contains(held)) fieldRef.current?.focus()
  }, [pages, fieldRef, opener])
  if (pages) return <pages.AgentMain fieldRef={fieldRef} dockControls={dockControls} />
  return <section className="agent-main mx-auto box-border flex min-h-0 h-full w-full max-w-data flex-col">
    <header className="flex min-w-0 items-center gap-2 bg-toolbar px-gutter">
      <span className="me-auto font-mono text-base font-normal">main agent</span>
      {dockControls}
    </header>
    {failed ? <Note className="mx-gutter" role="alert">cannot load the agent. check the connection, then retry.{' '}
      <Button onClick={() => setFailed(false)}>retry</Button></Note>
      : <SkeletonBody shape="chat" status="loading agent…" />}
  </section>
}

export function AgentDock({ panel, close, returnFocus }: { panel: boolean; close: () => void; returnFocus: () => HTMLElement | null }) {
  const panelRef = useRef<HTMLElement>(null)
  const composer = useRef<HTMLTextAreaElement>(null)
  const body = (closeControl: ReactNode) => <DockMain fieldRef={composer} opener={returnFocus} dockControls={<>
    <Link data-primitive="" className={`${iconButtonStyle} icon-button button inline-flex min-h-target-pointer min-w-target-pointer items-center justify-center pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`} data-ui="icon-button" aria-label="open agent page" title="open agent page" to="/agent" onClick={close}><Glyph name="open-page" /></Link>
    {closeControl}
  </>} />
  if (panel) {
    const dismiss = () => {
      close()
      const opener = returnFocus()
      if (opener) focusLanding(opener)
    }
    const rem = parseFloat(getComputedStyle(document.documentElement).fontSize)
    return <aside ref={panelRef} id="agent-dock" className="agent-dock relative flex min-h-0 min-w-0 flex-col bg-canvas" aria-label="agent dock" onKeyDown={(event) => {
      if (event.key === 'Tab' && !event.shiftKey && !event.defaultPrevented && !event.ctrlKey && !event.metaKey && !holdsFocus()) {
        const host = panelRef.current
        const stops = host ? tabbable(host) : []
        if (host && stops.length && event.target === stops.at(-1)) {
          const shell = document.querySelector<HTMLElement>('.app')
          const first = shell && tabbable(shell).find((el) => !host.contains(el))
          if (first) {
            event.preventDefault()
            focusLanding(first)
          }
        }
        return
      }
      if (event.key !== 'Escape' || event.defaultPrevented || composing(event) || holdsFocus()) return
      // React events from a portalled popup can bubble here even though focus is outside the panel.
      if (!event.currentTarget.contains(event.target as Node)) return
      event.preventDefault()
      dismiss()
    }}>
      <ResizeHandle name="agent-dock" label="resize agent dock" edge="left" min={22 * rem} max={() => 36 * rem} column={() => panelRef.current} />
      <div className="agent-dock-frame flex min-h-0 flex-1 overflow-clip [contain:paint] motion-safe:[.agent-dock:not(:has(:focus-visible))_&>section]:transition-[transform,opacity] motion-safe:[.agent-dock:not(:has(:focus-visible))_&>section]:duration-180 motion-safe:[.agent-dock:not(:has(:focus-visible))_&>section]:ease-out motion-safe:starting:[.agent-dock:not(:has(:focus-visible))_&>section]:transform-[translateX(12px)] motion-safe:starting:[.agent-dock:not(:has(:focus-visible))_&>section]:opacity-0">{body(<IconButton aria-label="close agent dock" onClick={dismiss}><Icon name="close" /></IconButton>)}</div>
    </aside>
  }
  const containSheetTab = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    if (event.key !== 'Tab' || event.defaultPrevented || event.ctrlKey || event.metaKey) return
    const stops = tabbable(event.currentTarget)
    if (!stops.length) return
    const first = stops[0]
    const last = stops.at(-1)!
    if (!event.shiftKey && event.target === last) {
      event.preventDefault()
      focusLanding(first)
    } else if (event.shiftKey && event.target === first) {
      event.preventDefault()
      focusLanding(last)
    }
  }
  const finalFocus = () => {
    const target = returnFocus()
    if (!target) return false as const
    if (target.tabIndex >= 0) return target
    // Base UI would focus the first tabbable child of a programmatically focused opener, such as a preview region.
    queueMicrotask(() => focusLanding(target))
    return false as const
  }
  return <Dialog open closeIcon={<Icon name="close" />} onOpenChange={close} title="agent" className="agent-sheet inset-[auto_0_0] flex h-[min(85dvh,48rem)] max-h-[calc(100dvh-12px)] w-[min(40rem,100%)] origin-bottom flex-col overflow-hidden rounded-control p-0 max-[700px]:[&_.icon-button]:size-target-coarse
    before:mt-[6px] before:h-[4px] before:w-[36px] before:flex-none before:self-center before:rounded-control before:bg-line-strong before:content-[''] [&>.dialog-title]:sr-only" closeLabel="close agent dock"
    initialFocus={composer} finalFocus={finalFocus}>
    {(cancel) => <div className="flex min-h-0 flex-1 flex-col" onKeyDown={containSheetTab}>{body(cancel)}</div>}
  </Dialog>
}
