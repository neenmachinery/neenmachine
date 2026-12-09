import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { Button, composing, Input, StateMessage } from '../ui'
import { setUrlParams, useUrlParams } from '../urlParams'
import { ApprovalCard, type Approvals } from './AgentApproval'
import { AgentRefusal, type AuditEvent, type Conversation, type Engine, type EngineStatus, readAudit, readConversation, type Tool, updateConversation } from './agentApi'
import { useAgentDelivery, type useAgentDrafts } from './useAgentDelivery'
import { useAgentThread } from './useAgentThread'

const date = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
export function AgentTime({ at }: { at: string }) {
  const timestamp = new Date(at)
  return <time dateTime={at}>{Number.isNaN(timestamp.valueOf()) ? at : date.format(timestamp)}</time>
}

function ConversationHeading({ row, locked, saved }: { row: Conversation; locked: boolean; saved: (row: Conversation) => void }) {
  const [title, setTitle] = useState<string>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const writing = useRef(false)
  const rename = useRef<HTMLButtonElement>(null)
  const input = useRef<HTMLInputElement>(null)
  const editing = title !== undefined

  useLayoutEffect(() => { if (editing) { input.current?.focus(); input.current?.select() } }, [editing])
  function closeRename() { setTitle(undefined); rename.current?.focus() }

  async function patch(change: { title: string } | { archived: boolean }) {
    if (writing.current) return
    writing.current = true
    setBusy(true)
    setError('')
    try {
      saved(await updateConversation(row.id, change))
      if ('title' in change) closeRename()
    } catch (cause) {
      setError(cause instanceof AgentRefusal ? cause.message : 'change not confirmed. check the conversation before retrying.')
      if (!(cause instanceof AgentRefusal)) {
        try { saved(await readConversation(row.id, new AbortController().signal)) } catch { /* keep existing history */ }
      }
    } finally { writing.current = false; setBusy(false) }
  }

  return <>
    <div className="agent-thread-heading">
      <h2 title={row.title}>{row.title}</h2>
      <div className="agent-actions">
        {row.archived_at ? <span className="agent-status">archived</span> : <Button ref={rename} aria-expanded={editing}
          busy={busy} onClick={() => editing ? closeRename() : setTitle(row.title)}>rename</Button>}
        <Button disabled={locked && !row.archived_at} busy={busy} onClick={() => void patch({ archived: !row.archived_at })}>{row.archived_at ? 'unarchive' : 'archive'}</Button>
      </div>
    </div>
    {editing && <form className="agent-rename" onSubmit={(event) => {
      event.preventDefault()
      if (title.trim() && title.trim() !== row.title) void patch({ title: title.trim() })
    }} onKeyDown={(event) => {
      if (event.key === 'Escape' && !busy) { event.stopPropagation(); closeRename() }
    }}>
      <Input ref={input} aria-label="conversation title" value={title} maxLength={200} readOnly={busy} onChange={(event) => setTitle(event.target.value)} />
      <Button type="submit" className="primary" busy={busy} disabled={!title.trim() || title.trim() === row.title}>save</Button>
      <Button busy={busy} onClick={closeRename}>cancel</Button>
    </form>}
    {error && <p className="agent-error agent-inset" role="alert">{error}</p>}
  </>
}

function AgentAudit({ id, version }: { id: string; version: number }) {
  const [events, setEvents] = useState<AuditEvent[]>()
  const [error, setError] = useState(false)
  const [retry, setRetry] = useState(0)
  useEffect(() => {
    const ctrl = new AbortController()
    void readAudit(id, ctrl.signal).then((rows) => {
      if (!ctrl.signal.aborted) { setEvents(rows); setError(false) }
    }, () => { if (!ctrl.signal.aborted) setError(true) })
    return () => ctrl.abort()
  }, [id, version, retry])
  return <div className="agent-audit" role="region" aria-label="conversation audit" tabIndex={0}>
    {error && <StateMessage role="alert" message="cannot load audit." action={<Button onClick={() => setRetry((n) => n + 1)}>retry audit</Button>} />}
    {events?.length ? <ol>{events.map((row) => <li key={row.id}>
      <div className="agent-audit-facts"><strong>{row.type}</strong><AgentTime at={row.at} /></div>
      <p className="agent-exact">{[row.tool, row.summary, row.decision, row.result].filter(Boolean).join(' · ')}</p>
      {(row.approval_id || row.delivery_id) && <p className="agent-exact agent-audit-ids">
        {[row.approval_id && `approval: ${row.approval_id}`, row.delivery_id && `delivery: ${row.delivery_id}`].filter(Boolean).join(' · ')}
      </p>}
    </li>)}</ol> : !error && <StateMessage message={events ? 'no audit events yet.' : 'loading audit…'} />}
  </div>
}

function ToolText({ tool }: { tool: Tool }) {
  return <><div className="chat-byline"><strong>{tool.name}</strong><span>{tool.status}</span></div>
    {tool.summary && <p className="chat-text">{tool.summary}</p>}</>
}

type ThreadProps = {
  id: string | null; engine?: Engine; checking: boolean; approvals: Approvals; drafts: ReturnType<typeof useAgentDrafts>
  check: () => void; updateStatus: (status: EngineStatus) => void; statusError: string; listError: string; changed: () => void; onFirstSend: (resolved: string) => void
}

export function AgentThread({ id, engine, checking, approvals, drafts, check, updateStatus, statusError, listError, changed, onFirstSend }: ThreadProps) {
  const thread = useAgentThread(id, { engine: updateStatus, approval: approvals.receive, changed, reconnect: () => { check(); approvals.refresh(); changed() } })
  const { conversation, messages, tools, partial, running, dispatch } = thread
  const scroll = useRef<HTMLDivElement>(null)
  const follow = useRef(true)
  const composer = useRef<HTMLTextAreaElement>(null)
  const field = useId()
  const tab = useUrlParams().get('tab')
  const audit = !!id && tab === 'audit'
  const ready = engine === 'ready' && (!id || thread.connected)
  const unavailable = engine === 'unavailable' || engine === 'connecting'
  const archived = !!conversation?.archived_at
  const canWrite = ready && !archived && !running
  const draft = useAgentDelivery(id, drafts, messages, canWrite, (resolved, message) => {
    changed()
    follow.current = true
    if (id === resolved) dispatch({ delivery: message })
    if (id === null) onFirstSend(resolved)
  }, () => updateStatus({ engine: 'unavailable' }))
  const cards = new Map(thread.approvals.map((approval) => [approval.id, approval]))
  for (const approval of approvals.pending) {
    const current = cards.get(approval.id)
    if (approval.conversation_id === id && (!current || current.state === 'pending')) cards.set(approval.id, approval)
  }
  for (const approval of approvals.settled.values()) if (approval.conversation_id === id) cards.set(approval.id, approval)
  const cardFor = (tool: Tool) => tool.approval_id ? cards.get(tool.approval_id)
    : [...cards.values()].reverse().find((approval) => approval.call_id === tool.call_id)

  useLayoutEffect(() => {
    if (follow.current && scroll.current) scroll.current.scrollTop = scroll.current.scrollHeight
  }, [messages, partial, tools, audit])

  const error = draft.error || thread.error
  const pendingApproval = [...cards.values()].some((approval) => approval.state === 'pending')
  const usingTool = tools.some((tool) => tool.status === 'running') || messages.some((message) => message.tool?.status === 'running')
  const status = unavailable ? 'agent unavailable' : !ready ? 'reconnecting' : pendingApproval ? 'waiting for approval'
    : running && usingTool ? 'using tool' : running || draft.sending ? 'thinking' : ''
  const showTool = (tool: Tool) => {
    const approval = cardFor(tool)
    return <><ToolText tool={tool} />{approval && <ApprovalCard approval={approval} approvals={approvals} />}</>
  }
  const blocked = !canWrite || !!draft.failed || draft.unresolved || !draft.text.trim()

  return <section className="agent-thread" aria-label={conversation?.title ?? 'message composer'}>
    {id && <>
      <div className="agent-thread-bar">
        {conversation && <ConversationHeading row={conversation} locked={running || !!draft.sending || pendingApproval}
          saved={(row) => { dispatch({ conversation: row }); changed() }} />}
        {conversation && <div className="agent-thread-view"><div className="agent-actions">
          <Button aria-pressed={!audit} onClick={() => void setUrlParams({ tab: null })}>transcript</Button>
          <Button aria-pressed={audit} onClick={() => void setUrlParams({ tab: 'audit' })}>audit</Button>
        </div><span className="agent-status" role="status">{status}</span></div>}
      </div>
      {audit ? <AgentAudit id={id} version={thread.auditVersion} /> : <div className="chat-scroll" ref={scroll} role="region" aria-label="message history" tabIndex={0}
        onScroll={(event) => {
          const box = event.currentTarget
          follow.current = box.scrollHeight - box.clientHeight - box.scrollTop < 32
        }}>
        {messages.length || partial || tools.length ? <ol className="chat-bubbles">
          {messages.map((message) => <li className={`chat-bubble${message.role === 'user' ? ' right' : ''}${message.tool && cardFor(message.tool) ? ' agent-tool-approval' : ''}`} key={message.id}>
            {message.tool ? showTool(message.tool) : <>
              <div className="chat-byline"><strong>{message.role === 'user' ? 'you' : message.role === 'assistant' ? 'agent' : message.role}</strong></div>
              {message.text && <p className="chat-text">{message.text}</p>}
            </>}
            {message.state === 'delivery_unknown' && message.delivery_id && <div className="agent-actions agent-delivery">
              <span>delivery unknown</span><Button disabled={!canWrite} busy={draft.sending} onClick={() => void draft.deliver(
                draft.failed?.body.delivery_id === message.delivery_id ? draft.failed.body :
                  { conversation_id: id, delivery_id: message.delivery_id!, text: message.text })}>retry delivery</Button>
            </div>}
          </li>)}
          {tools.map((tool) => <li className={`chat-bubble${cardFor(tool) ? ' agent-tool-approval' : ''}`} key={`tool:${tool.call_id}`}>{showTool(tool)}</li>)}
          {partial && <li className="chat-bubble" key={partial.id}>
            <div className="chat-byline"><strong>agent</strong></div><p className="chat-text">{partial.text}</p>
          </li>}
        </ol> : !thread.loadError && <div className="agent-empty"><StateMessage message={conversation ? 'no messages yet.' : 'loading conversation…'} /></div>}
      </div>}
    </>}
    {(statusError || listError || thread.loadError) && <div className="agent-error agent-inset" role="status">
      {statusError && <p className="agent-error">{statusError}</p>}
      {listError && <p className="agent-error">{listError}</p>}
      {thread.loadError && <p className="agent-error">{thread.loadError}</p>}
    </div>}
    {!archived && !audit && (!id || conversation) && <form className="agent-form" onSubmit={(event) => {
      event.preventDefault()
      if (blocked) return
      void draft.deliver({ conversation_id: id, text: draft.text.trim(), delivery_id: crypto.randomUUID() })
    }}>
      {!id && <p className="agent-status agent-compose-note">send to the most recent conversation, or start an inbox if none exists.</p>}
      {id && unavailable && <div className="agent-actions"><span role="status">agent unavailable</span><Button busy={checking} onClick={check}>retry connection</Button></div>}
      {error && <p className={messages.at(-1)?.role === 'notice' && messages.at(-1)?.text === error ? 'sr-only' : 'agent-error'} role="alert">{error}</p>}
      {draft.failed && !draft.failedOnServer && <div className="agent-actions agent-delivery">
        <span role="status">{draft.failed.unknown ? 'delivery unknown' : 'message not sent'}</span>
        <Button disabled={!canWrite} busy={draft.sending} onClick={() => draft.failed && void draft.deliver(draft.failed.body)}>retry delivery</Button>
        {!draft.failed.unknown && <Button busy={draft.sending} onClick={() => { draft.clearFailure(); composer.current?.focus() }}>edit message</Button>}
      </div>}
      <label className="sr-only" htmlFor={field}>message</label>
      <div className="agent-compose"><textarea id={field} className="input" ref={composer} rows={2} maxLength={8000}
        placeholder="write a message" disabled={!ready} readOnly={!!draft.failed || draft.sending} value={draft.text} onChange={(event) => draft.edit(event.target.value)}
        onKeyDown={(event) => {
          if (event.key !== 'Enter' || event.shiftKey || event.altKey || event.ctrlKey || event.metaKey || composing(event)
            || window.matchMedia('(pointer: coarse)').matches) return
          event.preventDefault()
          if (!blocked && !draft.sending) event.currentTarget.form?.requestSubmit()
        }} />
        {running ? <Button busy={thread.aborting} onClick={() => void thread.abort()}>abort</Button> :
          <Button type="submit" className="primary" disabled={blocked} busy={draft.sending}>send</Button>}
      </div>
      <p className="agent-status agent-compose-hint">enter to send, shift+enter for a new line</p>
    </form>}
  </section>
}
