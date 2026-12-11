import { createContext, type ReactNode, useRef, useSyncExternalStore } from 'react'
import { Link } from 'react-router'
import { ResizeHandle } from './AppShell'
import { Dialog, focusInModal } from './Dialog'
import { date } from './Time'
import { defaultConversationTitle, plainPreview } from './pages/agentApi'
import { iconButtonStyle, Button, composing, focusLanding, Glyph, holdsFocus, Icon, IconButton, Menu } from './ui'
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
  const { id, retain, startConversation, newPending, inbox, thread } = useAgentSession()
  const switcher = useRef<HTMLButtonElement>(null)
  const panelRef = useRef<HTMLElement>(null)
  const composer = useRef<HTMLTextAreaElement>(null)
  const focusComposer = useRef(false)
  const title = thread.conversation?.title ?? inbox.rows?.find(row => row.id === id)?.title ?? 'Conversations'
  const full = id ? `/agent?${new URLSearchParams({ id })}` : '/agent'
  const body = (closeControl: ReactNode) => <AgentThread dockBar={{
    composer,
    switcher: <Menu label="recent conversations" finalFocus={() => {
      if (!focusComposer.current) return !focusInModal()
      focusComposer.current = false
      return composer.current ?? true
    }} trigger={<Button ref={switcher} className="ghost agent-dock-switcher flex min-w-0 max-w-full items-center gap-[6px] justify-self-start font-medium [&>.glyph]:flex-none [&>.glyph]:rotate-90" aria-label={`switch conversation: ${title}`} title={title}>
      <span className="truncate">{title}</span><Glyph name="chevron" />
    </Button>}>
      {(inbox.rows ?? []).map(row => <button key={row.id} type="button" aria-current={row.id === id ? 'true' : undefined} onClick={() => retain(row.id)}>
        <span className="truncate">{(row.id === id ? title : row.title) === defaultConversationTitle
          ? `Untitled · ${plainPreview(row.preview).trim() || date.format(new Date(row.updated_at))}` : row.id === id ? title : row.title}</span>
      </button>)}
      <button type="button" className="justify-start font-medium" data-ui="menu-item" aria-label="New conversation"
        disabled={newPending} onClick={() => { focusComposer.current = true; startConversation() }}>
        <Glyph name="plus" />New
      </button>
    </Menu>,
    controls: <Link data-primitive="" className={`${iconButtonStyle} icon-button inline-flex min-h-target-pointer min-w-target-pointer items-center justify-center pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`} data-ui="icon-button" aria-label="open agent page" title="open agent page" to={full} onClick={close}><Glyph name="open-page" /></Link>,
    close: closeControl,
  }} />
  if (panel) {
    const dismiss = () => {
      close()
      const opener = returnFocus()
      if (opener) focusLanding(opener)
    }
    const rem = parseFloat(getComputedStyle(document.documentElement).fontSize)
    return <aside ref={panelRef} id="agent-dock" className="agent-dock relative flex min-h-0 min-w-0 flex-col bg-canvas [&>.resize-handle]:[inset-inline:-4px_auto]" aria-label="agent dock" onKeyDown={(event) => {
      if (event.key !== 'Escape' || event.defaultPrevented || composing(event) || holdsFocus()) return
      // React events from a portalled popup can bubble here even though focus is outside the panel.
      if (!event.currentTarget.contains(event.target as Node)) return
      event.preventDefault()
      dismiss()
    }}>
      <div className="agent-dock-frame flex min-h-0 flex-1 overflow-clip [contain:paint] motion-safe:[.agent-dock:not(:has(:focus-visible))_&>section]:transition-[transform,opacity] motion-safe:[.agent-dock:not(:has(:focus-visible))_&>section]:duration-180 motion-safe:[.agent-dock:not(:has(:focus-visible))_&>section]:ease-out motion-safe:starting:[.agent-dock:not(:has(:focus-visible))_&>section]:transform-[translateX(12px)] motion-safe:starting:[.agent-dock:not(:has(:focus-visible))_&>section]:opacity-0">{body(<IconButton aria-label="close agent dock" onClick={dismiss}><Icon name="close" /></IconButton>)}</div>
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
  return <Dialog open closeIcon={<Icon name="close" />} onOpenChange={close} title="agent" className="agent-sheet inset-[auto_0_0] flex h-[min(85dvh,48rem)] max-h-[calc(100dvh-12px)] w-[min(40rem,100%)] origin-bottom flex-col overflow-hidden rounded-control p-0
    before:mt-[6px] before:h-[4px] before:w-[36px] before:flex-none before:self-center before:rounded-control before:bg-line-strong before:content-[''] [&>.dialog-title]:sr-only" closeLabel="close agent dock"
    initialFocus={switcher} finalFocus={finalFocus}>
    {body}
  </Dialog>
}
