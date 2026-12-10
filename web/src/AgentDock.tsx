import { createContext, type ReactNode, useRef, useState, useSyncExternalStore } from 'react'
import { Link } from 'react-router'
import { ResizeHandle } from './AppShell'
import { Dialog } from './Dialog'
import { Button, composing, focusLanding, Glyph, holdsFocus, Icon, IconButton, Menu } from './ui'
import { useAgentSession } from './pages/AgentSession'
import { AgentThread } from './pages/AgentThread'

export const PreviewDockTrigger = createContext<ReactNode>(null)

const panelQuery = () => window.matchMedia('(min-width: 1101px) and (pointer: fine)')
function subscribe(change: () => void) {
  const media = panelQuery()
  media.addEventListener('change', change)
  return () => media.removeEventListener('change', change)
}
export const useAgentPanel = () => useSyncExternalStore(subscribe, () => panelQuery().matches)

export function AgentDock({ panel, close, returnFocus }: { panel: boolean; close: () => void; returnFocus: () => HTMLElement | null }) {
  const { id, retain, inbox, auto, draft, newConversation, thread } = useAgentSession()
  const { create, creating } = newConversation
  const switcher = useRef<HTMLButtonElement>(null)
  const panelRef = useRef<HTMLElement>(null)
  const [focusId, setFocusId] = useState<string | null>(null)
  const title = thread.conversation?.title ?? inbox.rows?.find(row => row.id === id)?.title ?? 'Conversations'
  const full = id ? `/agent?${new URLSearchParams({ id })}` : '/agent'
  const body = (closeControl: ReactNode) => <AgentThread focusComposer={!!id && id === focusId} dockBar={{
    switcher: <Menu label="recent conversations" trigger={<Button ref={switcher} className="ghost agent-dock-switcher" aria-label={`switch conversation: ${title}`} title={title}>
      <span>{title}</span><Glyph name="chevron" />
    </Button>}>
      {(inbox.rows ?? []).map(row => <button key={row.id} type="button" aria-current={row.id === id ? 'true' : undefined} onClick={() => { setFocusId(null); retain(row.id) }}>
        <span>{row.id === id ? title : row.title}</span>
      </button>)}
      <Button busy={creating} disabled={draft.pendingDelivery?.conversation_id === null} onClick={() => void create((next) => { retain(next); setFocusId(next) })}>New conversation</Button>
    </Menu>,
    controls: <>
      <span className="agent-status" title={auto ? 'auto-approve' : undefined}>{auto && 'auto-approve'}</span>
      <Link className="icon-button" data-ui="icon-button" aria-label="open agent page" title="open agent page" to={full} onClick={close}><Glyph name="open-page" /></Link>
    </>,
    close: closeControl,
  }} />
  if (panel) {
    const dismiss = () => {
      close()
      const opener = returnFocus()
      if (opener) focusLanding(opener)
    }
    const rem = parseFloat(getComputedStyle(document.documentElement).fontSize)
    return <aside ref={panelRef} id="agent-dock" className="agent agent-dock" aria-label="agent dock" onKeyDown={(event) => {
      if (event.key !== 'Escape' || event.defaultPrevented || composing(event) || holdsFocus()) return
      // React events from a portalled popup can bubble here even though focus is outside the panel.
      if (!event.currentTarget.contains(event.target as Node)) return
      event.preventDefault()
      dismiss()
    }}>
      {body(<IconButton aria-label="close agent dock" onClick={dismiss}><Icon name="close" /></IconButton>)}
      <ResizeHandle name="agent-dock" label="resize agent dock" edge="left" min={22 * rem} max={() => 36 * rem} column={() => panelRef.current} />
    </aside>
  }
  const finalFocus = () => {
    const target = returnFocus()
    if (!target) return false as const
    if (target.tabIndex >= 0) return target
    // Base UI would focus the first tabbable child of a programmatically focused opener, such as a preview region.
    queueMicrotask(() => focusLanding(target))
    return false as const
  }
  return <Dialog open closeIcon={<Icon name="close" />} onOpenChange={close} title="agent" className="agent agent-sheet" closeLabel="close agent dock"
    initialFocus={switcher} finalFocus={finalFocus}>
    {body}
  </Dialog>
}
