import { useEffect, useReducer, useRef, useState } from 'react'
import { ListDetail } from '../ListDetail'
import { Button, Input, PageHeader, StateMessage } from '../ui'
import { selectRow, setUrlParams, useUrlParams, useUrlSearch } from '../urlParams'
import { ApprovalCard } from './AgentApproval'
import { AgentRefusal, connectionFailure, type ConversationRow, createConversation, type Engine, type EngineStatus, listConversations, readEngine } from './agentApi'
import { AgentThread, AgentTime } from './AgentThread'
import { useAgentApprovals } from './useAgentApprovals'
import { useAgentDrafts } from './useAgentDelivery'

export function Component() {
  const params = useUrlParams()
  const id = params.get('id')
  const archived = params.get('archived') === 'true'
  const q = (params.get('q') ?? '').trim().slice(0, 200)
  const [search, setSearch] = useUrlSearch({ drop: [], trim: true })
  const [version, changed] = useReducer((n: number) => n + 1, 0)
  const [list, setList] = useState<{ archived: boolean; q: string; rows: ConversationRow[] }>()
  const [listError, setListError] = useState('')
  const [engine, setEngine] = useState<Engine>()
  const [statusError, setStatusError] = useState('')
  const [auto, setAuto] = useState(false)
  const [checking, setChecking] = useState(false)
  const [creating, setCreating] = useState(false)
  const [createError, setCreateError] = useState('')
  const statusRead = useRef<AbortController>(null)
  const createPending = useRef(false)
  const selection = useRef({ id, archived })
  selection.current = { id, archived }
  const approvals = useAgentApprovals(changed)
  const drafts = useAgentDrafts()

  function updateStatus({ engine, reason }: EngineStatus) {
    setEngine(engine)
    setStatusError(engine === 'ready' ? '' : connectionFailure('status', new Error(reason || `engine ${engine}`)))
  }

  function check() {
    statusRead.current?.abort()
    const ctrl = new AbortController()
    statusRead.current = ctrl
    setChecking(true)
    void readEngine(ctrl.signal).then((next) => {
      if (ctrl.signal.aborted) return
      setAuto(next.auto)
      updateStatus(next)
    }, (cause) => {
      if (ctrl.signal.aborted) return
      setEngine('unavailable')
      setStatusError(connectionFailure('status', cause))
    }).finally(() => { if (!ctrl.signal.aborted) setChecking(false) })
  }

  useEffect(() => {
    check()
    const resume = () => { if (!document.hidden) { check(); changed() } }
    window.addEventListener('focus', resume)
    document.addEventListener('visibilitychange', resume)
    return () => {
      statusRead.current?.abort()
      window.removeEventListener('focus', resume)
      document.removeEventListener('visibilitychange', resume)
    }
  }, [])

  useEffect(() => {
    const ctrl = new AbortController()
    void listConversations(archived, q, ctrl.signal).then((rows) => {
      if (ctrl.signal.aborted) return
      setList({ archived, q, rows })
      setListError('')
    }, (cause) => { if (!ctrl.signal.aborted) setListError(connectionFailure('list', cause)) })
    return () => ctrl.abort()
  }, [archived, q, version])

  async function create() {
    if (createPending.current) return
    const from = selection.current
    createPending.current = true
    setCreating(true)
    setCreateError('')
    try {
      const row = await createConversation()
      changed()
      if (selection.current.id === from.id && selection.current.archived === from.archived) {
        await setUrlParams({ id: row.id, archived: null, tab: null, q: null }, { push: true })
      }
    } catch (cause) {
      setCreateError(cause instanceof AgentRefusal ? cause.message : 'creation not confirmed. check the list before retrying.')
      changed()
    } finally { createPending.current = false; setCreating(false) }
  }

  const unavailable = engine === 'unavailable' || engine === 'connecting'
  const listed = list?.archived === archived && list.q === q
  const rows = listed ? list.rows.map((row) => ({ ...row, unavailable, needsApproval: row.pending_approvals > 0
    || approvals.pending.some((approval) => approval.conversation_id === row.id) })) : []
  const thread = (threadId: string | null) => <AgentThread key={threadId} id={threadId} engine={engine} checking={checking}
    approvals={approvals} drafts={drafts} check={check} updateStatus={updateStatus} statusError={statusError} listError={listError} changed={changed} onFirstSend={(resolved) => {
      if (selection.current.id === null && !selection.current.archived) void setUrlParams({ id: resolved }, { push: true })
    }} />

  return <main className={`agent${id ? ' agent-selected' : ''}${archived ? ' agent-archived' : ''}`}>
    <PageHeader title="agent"><span className="agent-status" role="status">{unavailable ? 'agent unavailable' : engine ? '' : 'checking connection'}</span>
      {auto && <span className="agent-status">auto-approve</span>}
      {archived && !id && statusError && <span className="agent-error" role="status">{statusError}</span>}
      {unavailable && <Button busy={checking} onClick={check}>retry connection</Button>}
    </PageHeader>
    {!!(approvals.pending.length || approvals.readError || approvals.error) && <aside className="agent-tray" aria-labelledby="agent-tray-title">
      <div className="agent-tray-heading"><h2 id="agent-tray-title">needs approval <span>{approvals.pending.length || ''}</span></h2></div>
      {approvals.error && <p role="alert" className="agent-error">{approvals.error}</p>}
      {approvals.readError && <div className="agent-actions"><p role="alert" className="agent-error">{approvals.readError}</p><Button onClick={approvals.refresh}>retry</Button></div>}
      {approvals.pending.length > 0 && <div className="agent-tray-cards" role="region" aria-label="pending approval requests" tabIndex={0}>
        {approvals.pending.map((approval) => <ApprovalCard key={approval.id} approval={approval} approvals={approvals} />)}
      </div>}
    </aside>}
    <div className="agent-workspace">
      <ListDetail items={rows} title={(row) => <span className="row-title">{row.title}</span>} href={() => null} backLabel="conversations"
        meta={(row) => <div className="agent-row-meta">
          <span className="agent-preview">{row.match ? row.match.snippet.map(({ text, hit }, i) => hit ? <mark key={i}>{text}</mark> : text) : row.preview || 'no messages yet'}</span>
          <span className="agent-row-facts"><AgentTime at={row.updated_at} />
            {row.needsApproval && <span className="agent-needs">needs approval</span>}
            {row.running && !row.unavailable && <span>running</span>}{row.unavailable && <span>unavailable</span>}
          </span>
        </div>} panel={(threadId) => thread(threadId)} toolbar={<div className="agent-list-tools">
          <div className="agent-actions"><Button className="primary" busy={creating} onClick={() => void create()}>new conversation</Button>
            <Button aria-pressed={archived} onClick={() => void setUrlParams({ ...selectRow(params, null), archived: archived ? null : 'true' })}>archived</Button></div>
          <Input type="search" aria-label="search conversations" placeholder="search conversations" maxLength={200}
            value={search} onChange={(event) => setSearch(event.target.value)} />
          {createError && <p role="alert" className="agent-error">{createError}</p>}
        </div>}>
        {listError ? <StateMessage role="alert" message={listError} action={<Button onClick={changed}>retry list</Button>} />
          : !listed ? <StateMessage message="loading conversations…" />
          : !rows.length && <StateMessage message={q ? 'no matching conversations.' : archived ? 'no archived conversations.' : 'no conversations yet.'} />}
      </ListDetail>
      {!id && !archived && thread(null)}
    </div>
  </main>
}
