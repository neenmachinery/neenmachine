import { type ReactNode, useState } from 'react'
import { useLocation } from 'react-router'
import { setUrlParams, useUrlParams } from '../urlParams'
import { useAgentPageContext } from '../AgentContextRef'
import { Button, StateMessage } from '../ui'
import { AgentAccounts } from './AgentAccounts'
import { AgentComposer } from './AgentComposer'
import { ConversationHeading, ThreadBack } from './AgentHeader'
import { useAgentSession } from './AgentSession'
import { AgentAudit, AgentTranscript } from './AgentTranscript'
import { dockPrompts, workspacePrompts } from './agentPrompts'
import { type Tool } from './agentApi'

export function AgentThread({ fullPage = false, listError = '', focusComposer = false, onBack, dockBar }: { fullPage?: boolean; listError?: string; focusComposer?: boolean; onBack?: () => void; dockBar?: { switcher: ReactNode; controls: ReactNode; close: ReactNode } }) {
  const { id, engine, hostContext, checking, approvals, check, statusError, changed, thread, draft, ready, archived, canWrite, inbox, retryInbox, newConversation } = useAgentSession()
  const { conversation, running, dispatch } = thread
  const tab = useUrlParams().get('tab')
  const [dockView, setDockView] = useState({ id, audit: false })
  if (dockBar && dockView.id !== id) setDockView({ id, audit: false })
  const audit = !!id && (fullPage ? tab === 'audit' : dockView.audit)
  const setAudit = (on: boolean) => fullPage ? void setUrlParams({ tab: on ? 'audit' : null }) : setDockView({ id, audit: on })
  const unavailable = engine === 'unavailable' || engine === 'connecting'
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
  const status = unavailable ? 'agent unavailable' : !ready ? 'reconnecting' : pendingApproval ? 'waiting for approval' : ''

  const heading = conversation ? <ConversationHeading key={id} onBack={onBack} dock={!!dockBar} row={conversation}
    locked={running || !!draft.sending || pendingApproval} saved={(row) => { dispatch({ conversation: row }); changed() }}
    audit={audit} setAudit={setAudit} status={status} /> : null
  const inboxState = dockBar && !id && (!inbox.rows || inbox.error) && (inbox.error
    ? <StateMessage role="alert" message={inbox.error} action={<Button onClick={retryInbox}>retry list</Button>} />
    : <StateMessage message="loading conversations…" />)
  return <section className={stage ? 'agent-thread agent-thread-start' : 'agent-thread'} aria-label={conversation?.title ?? 'message composer'}>
    {dockBar ? <header className="agent-dock-bar">
      {dockBar.switcher}
      {dockBar.controls}
      {heading ?? <AgentAccounts />}
      {dockBar.close}
    </header> : (heading || onBack) && <header className="agent-thread-bar">
      {heading ?? <div className="agent-thread-heading">{onBack && <ThreadBack onBack={onBack} />}<h2>conversation</h2></div>}
    </header>}
    {dockBar && newConversation.createError && <p className="agent-error agent-inset" role="alert">{newConversation.createError}</p>}
    {inboxState}
    {id && <>
      {audit ? <AgentAudit id={id} version={thread.auditVersion} /> :
        !stage && <AgentTranscript key={id} id={id} thread={thread} draft={draft} approvals={approvals} cardFor={cardFor} canWrite={canWrite} />}
    </>}
    {(statusError || listError || thread.loadError || (!fullPage && approvals.error)) && <div className="agent-error agent-inset" role="status">
      {[statusError, listError, thread.loadError, !fullPage && approvals.error].filter(Boolean).map((error, index) => <p key={index} className="agent-error">{error}</p>)}
    </div>}
    {!inboxState && !archived && !audit && (!id || conversation) && <AgentComposer key={id} focusOnReady={focusComposer} id={id} draft={draft} thread={thread} ready={ready} canWrite={canWrite}
      unavailable={unavailable} checking={checking} check={check} context={context} removeContext={page.removeContext}
      stage={stage} newConversation={fullPage && !id} prompts={prompts} />}
  </section>
}
