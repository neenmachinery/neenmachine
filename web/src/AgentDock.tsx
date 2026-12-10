import { createContext, type ReactNode, useState, useSyncExternalStore } from 'react'
import { Link } from 'react-router'
import { Dialog } from './Dialog'
import { Button, composing, focusLanding, Glyph, holdsFocus, Icon, IconButton, StateMessage } from './ui'
import { AgentAccounts } from './pages/AgentAccounts'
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
  const { id, retain, inbox, retryInbox, auto, draft, newConversation } = useAgentSession()
  const { create, creating, createError } = newConversation
  const [focusId, setFocusId] = useState<string | null>(null)
  const full = id ? `/agent?${new URLSearchParams({ id })}` : '/agent'
  const body = <>{createError && <p className="agent-error agent-inset" role="alert">{createError}</p>}{!id && inbox.loading ? <StateMessage message="loading conversations…" />
    : !id && inbox.error ? <StateMessage role="alert" message={inbox.error} action={<Button onClick={retryInbox}>retry list</Button>} />
    : <AgentThread key={id} focusComposer={!!id && id === focusId} />}</>
  const bar = (closeControl: ReactNode) => <div className="agent-dock-bar">
    <Button className="primary" busy={creating} disabled={draft.pendingDelivery?.conversation_id === null} onClick={() => void create((next) => { retain(next); setFocusId(next) })}>new conversation</Button>
    <Link className="icon-button" aria-label="open agent page" title="open agent page" to={full} onClick={close}><Glyph name="open-page" /></Link>
    {auto && <span className="agent-status">auto-approve</span>}
    <AgentAccounts />
    {closeControl}
  </div>
  if (panel) {
    const dismiss = () => {
      close()
      const opener = returnFocus()
      if (opener) focusLanding(opener)
    }
    return <aside id="agent-dock" className="agent agent-dock" aria-label="agent dock" onKeyDown={(event) => {
      if (event.key !== 'Escape' || event.defaultPrevented || composing(event) || holdsFocus()) return
      // React events from a portalled popup can bubble here even though focus is outside the panel.
      if (!event.currentTarget.contains(event.target as Node)) return
      event.preventDefault()
      dismiss()
    }}>
      {bar(<IconButton aria-label="close agent dock" onClick={dismiss}><Icon name="close" /></IconButton>)}
      {body}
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
    initialFocus="title" finalFocus={finalFocus}>
    {(cancel) => <>{bar(cancel)}{body}</>}
  </Dialog>
}
