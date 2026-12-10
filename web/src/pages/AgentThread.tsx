import { useState } from 'react'
import { Button } from '../ui'
import { setUrlParams, useUrlParams } from '../urlParams'
import { useAgentPageContext } from '../AgentContextRef'
import { AgentComposer } from './AgentComposer'
import { ConversationHeading } from './AgentHeader'
import { useAgentSession } from './AgentSession'
import { AgentAudit, AgentTranscript } from './AgentTranscript'
import { type Tool } from './agentApi'

export function AgentThread({ fullPage = false, listError = '', focusComposer = false }: { fullPage?: boolean; listError?: string; focusComposer?: boolean }) {
  const { id, engine, hostContext, checking, approvals, check, statusError, changed, thread, draft, ready, archived, canWrite } = useAgentSession()
  const { conversation, messages, tools, running, dispatch } = thread
  const tab = useUrlParams().get('tab')
  const [dockAudit, setDockAudit] = useState(false)
  const audit = !!id && (fullPage ? tab === 'audit' : dockAudit)
  const setAudit = (on: boolean) => fullPage ? void setUrlParams({ tab: on ? 'audit' : null }) : setDockAudit(on)
  const unavailable = engine === 'unavailable' || engine === 'connecting'
  const { context, removeContext } = useAgentPageContext()
  const cards = new Map(thread.approvals.map((approval) => [approval.id, approval]))
  for (const approval of approvals.pending) {
    const current = cards.get(approval.id)
    if (approval.conversation_id === id && (!current || current.state === 'pending')) cards.set(approval.id, approval)
  }
  for (const approval of approvals.settled.values()) if (approval.conversation_id === id) cards.set(approval.id, approval)
  const cardFor = (tool: Tool) => tool.approval_id ? cards.get(tool.approval_id)
    : [...cards.values()].reverse().find((approval) => approval.call_id === tool.call_id)
  const pendingApproval = [...cards.values()].some((approval) => approval.state === 'pending')
  const usingTool = tools.some((tool) => tool.status === 'running') || messages.some((message) => message.tool?.status === 'running')
  const status = unavailable ? 'agent unavailable' : !ready ? 'reconnecting' : pendingApproval ? 'waiting for approval'
    : running && usingTool ? 'using tool' : running || draft.sending ? 'thinking' : ''

  return <section className="agent-thread" aria-label={conversation?.title ?? 'message composer'}>
    {id && <>
      {conversation && <div className="agent-thread-bar">
        <ConversationHeading row={conversation} locked={running || !!draft.sending || pendingApproval}
          saved={(row) => { dispatch({ conversation: row }); changed() }} />
        <div className="agent-thread-view"><div className="agent-actions">
          <Button aria-pressed={!audit} onClick={() => setAudit(false)}>transcript</Button>
          <Button aria-pressed={audit} onClick={() => setAudit(true)}>audit</Button>
        </div><span className="agent-status" role="status">{status}</span></div>
      </div>}
      {audit ? <AgentAudit id={id} version={thread.auditVersion} /> :
        <AgentTranscript id={id} thread={thread} draft={draft} approvals={approvals} cardFor={cardFor} canWrite={canWrite} />}
    </>}
    {(statusError || listError || thread.loadError || (!fullPage && approvals.error)) && <div className="agent-error agent-inset" role="status">
      {[statusError, listError, thread.loadError, !fullPage && approvals.error].filter(Boolean).map((error, index) => <p key={index} className="agent-error">{error}</p>)}
    </div>}
    {!archived && !audit && (!id || conversation) && <AgentComposer focusOnReady={focusComposer} id={id} draft={draft} thread={thread} ready={ready} canWrite={canWrite}
      unavailable={unavailable} checking={checking} check={check} context={hostContext ? context : undefined} removeContext={removeContext} />}
  </section>
}
