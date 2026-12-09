import { createContext, type ReactNode, useSyncExternalStore } from 'react'
import { Link } from 'react-router'
import { Dialog } from './Dialog'
import { Button, Icon, IconButton, StateMessage } from './ui'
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

export function AgentDock({ panel, close, returnFocus }: { panel: boolean; close: () => void; returnFocus: () => HTMLElement | false }) {
  const { id, inbox, retryInbox } = useAgentSession()
  const full = id ? `/agent?${new URLSearchParams({ id })}` : '/agent'
  const body = <>{!id && inbox.loading ? <StateMessage message="loading conversations…" />
    : !id && inbox.error ? <StateMessage role="alert" message={inbox.error} action={<Button onClick={retryInbox}>retry list</Button>} />
    : <AgentThread key={id} />}</>
  const bar = (closeControl: ReactNode) => <div className="agent-dock-bar">
    {panel && <h2>agent</h2>}
    <Link className="button ghost" to={full} onClick={close}>open agent page</Link>
    {closeControl}
  </div>
  if (panel) return <aside id="agent-dock" className="agent agent-dock" aria-label="agent dock">
    {bar(<IconButton aria-label="close agent dock" onClick={() => { close(); (returnFocus() || null)?.focus() }}><Icon name="close" /></IconButton>)}
    {body}
  </aside>
  return <Dialog open onOpenChange={close} title="agent" className="agent agent-sheet" closeLabel="close agent dock"
    initialFocus="title" finalFocus={returnFocus}>
    {(cancel) => <>{bar(cancel)}{body}</>}
  </Dialog>
}
