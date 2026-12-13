import { type ReactNode, useState } from 'react'
import { useLocation } from 'react-router'
import { setUrlParams, useUrlParams } from '../urlParams'
import { useAgentPageContext } from '../AgentContextRef'
import { Button, StateMessage } from '../ui'
import { AgentAccounts } from './AgentAccounts'
import { AgentComposer, AgentFeedback } from './AgentComposer'
import { ConversationHeading, ThreadBack } from './AgentHeader'
import { useAgentSession } from './AgentSession'
import { AgentAudit, AgentTranscript } from './AgentTranscript'
import { dockPrompts, workspacePrompts } from './agentPrompts'
import { type Tool } from './agentApi'

export function AgentThread({ fullPage = false, onBack, dockBar }: { fullPage?: boolean; onBack?: () => void; dockBar?: { composer: React.RefObject<HTMLTextAreaElement | null>; switcher: ReactNode; controls: ReactNode; close: ReactNode } }) {
  const { id, hostContext, approvals, changed, thread, draft, ready, archived, canWrite, inbox, retryInbox, awaitingRecent } = useAgentSession()
  const { conversation, running, dispatch } = thread
  const tab = useUrlParams().get('tab')
  const [dockView, setDockView] = useState({ id, audit: false })
  if (dockBar && dockView.id !== id) setDockView({ id, audit: false })
  const audit = !!id && (fullPage ? tab === 'audit' : dockView.audit)
  const setAudit = (on: boolean) => fullPage ? void setUrlParams({ tab: on ? 'audit' : null }) : setDockView({ id, audit: on })
  const page = useAgentPageContext()
  const context = hostContext ? page.context : undefined
  const { pathname } = useLocation()
  const empty = !archived && (!id || (!!conversation && !thread.messages.length && !running && !draft.sending))
  const stage = fullPage && empty && !audit
  const prompts = fullPage ? (stage ? workspacePrompts : undefined) : dockPrompts(pathname, context)
  const cards = new Map(thread.approvals.map((approval) => [approval.id, approval]))
  for (const approval of approvals.pending) {
    const current = cards.get(approval.id)
    if (approval.conversation_id === id && (!current || current.state === 'pending')) cards.set(approval.id, approval)
  }
  for (const approval of approvals.settled.values()) if (approval.conversation_id === id) cards.set(approval.id, approval)
  const cardFor = (tool: Tool) => tool.approval_id ? cards.get(tool.approval_id)
    : [...cards.values()].reverse().find((approval) => approval.call_id === tool.call_id)
  const pendingApproval = [...cards.values()].some((approval) => approval.state === 'pending')
  const status = pendingApproval ? 'waiting for approval' : ''

  const heading = conversation ? <ConversationHeading key={id} onBack={onBack} dock={!!dockBar} row={conversation}
    locked={running || !!draft.sending || pendingApproval} saved={(row) => { dispatch({ conversation: row }); changed() }}
    audit={audit} setAudit={setAudit} status={status} /> : null
  const inboxState = dockBar && awaitingRecent && (!inbox.rows || inbox.error) && (inbox.error
    ? <StateMessage role="alert" message={inbox.error} action={<Button onClick={retryInbox}>retry list</Button>} />
    : <StateMessage message="loading conversations…" />)
  const showComposer = !inboxState && !archived && !audit && (!id || !!conversation)
  return <section className={`agent-thread flex min-h-0 min-w-0 flex-1 flex-col ${stage ? 'agent-thread-start overflow-y-auto [&>form]:my-auto' : ''}`} aria-label={conversation?.title ?? 'message composer'}>
    {dockBar ? <header className="agent-dock-bar grid flex-none grid-cols-[minmax(0,1fr)_repeat(3,auto)] grid-rows-[48px] items-center px-[8px] [&>:is(.button,.icon-button)]:row-start-1 [.agent-sheet_&]:grid-rows-[44px] [.agent-sheet_&]:px-[4px]">
      {dockBar.switcher}
      {dockBar.controls}
      {heading ?? <AgentAccounts />}
      {dockBar.close}
    </header> : (heading || onBack) && <header className="agent-thread-bar flex-none border-b border-line-soft">
      {heading ?? <div className="flex min-h-[47px] items-center gap-[8px] px-[12px] [&>:is(.button,.icon-button)]:flex-none [@media(max-width:700px)]:pt-[env(safe-area-inset-top)] [@media(max-width:700px)]:ps-[max(4px,env(safe-area-inset-left))] [@media(max-width:700px)]:pe-[max(4px,env(safe-area-inset-right))]">{onBack && <ThreadBack onBack={onBack} />}<h2 className="m-0 min-w-0 flex-1 wrap-anywhere text-[15px]">conversation</h2></div>}
    </header>}
    {inboxState}
    {(id || (dockBar && draft.sending)) && <>
      {audit && id ? <AgentAudit id={id} version={thread.auditVersion} /> :
        !stage && <AgentTranscript key={id} thread={thread} draft={draft} approvals={approvals} cardFor={cardFor} />}
    </>}
    {!fullPage && approvals.error && <p className="m-0 wrap-anywhere text-[color:color-mix(in_srgb,var(--color-fg)_70%,var(--color-danger))] px-gutter py-[8px]" role="status">{approvals.error}</p>}
    {showComposer ? <AgentComposer key={id} composerRef={dockBar?.composer} id={id} draft={draft} thread={thread} ready={ready} canWrite={canWrite}
      context={context} removeContext={page.removeContext}
      stage={stage} prompts={prompts} /> : <div className="px-gutter py-[8px] empty:hidden"><AgentFeedback /></div>}
  </section>
}
