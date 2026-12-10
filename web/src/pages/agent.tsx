import { useEffect, useRef, useState } from 'react'
import { ListDetail } from '../ListDetail'
import { Button, Input, PageHeader, StateMessage } from '../ui'
import { selectRow, setUrlParams, useUrlParams, useUrlSearch } from '../urlParams'
import { AgentAccounts } from './AgentAccounts'
import { ApprovalCard } from './AgentApproval'
import { AgentRefusal, connectionFailure, type ConversationRow, createConversation, listConversations } from './agentApi'
import { AgentThread } from './AgentThread'
import { AgentTime } from './AgentHeader'
import { useAgentSession } from './AgentSession'

export function Component() {
  const params = useUrlParams()
  const id = params.get('id')
  const archived = params.get('archived') === 'true'
  const q = (params.get('q') ?? '').trim().slice(0, 200)
  const [search, setSearch] = useUrlSearch({ drop: [], trim: true })
  const { version, changed, engine, statusError, auto, checking, check, approvals, id: threadId } = useAgentSession()
  const [list, setList] = useState<{ archived: boolean; q: string; rows: ConversationRow[] }>()
  const [listError, setListError] = useState('')
  const [creating, setCreating] = useState(false)
  const [createError, setCreateError] = useState('')
  const createPending = useRef(false)
  const selection = useRef({ id, archived })
  selection.current = { id, archived }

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


  return <main className={`agent${id ? ' agent-selected' : ''}${archived ? ' agent-archived' : ''}`}>
    <PageHeader title="agent"><span className="agent-status" role="status">{unavailable ? 'agent unavailable' : engine ? '' : 'checking connection'}</span>
      {auto && <span className="agent-status">auto-approve</span>}
      {archived && !id && statusError && <span className="agent-error" role="status">{statusError}</span>}
      {unavailable && <Button busy={checking} onClick={check}>retry connection</Button>}
      <AgentAccounts />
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
        </div>} panel={() => <AgentThread key={threadId} listError={listError} fullPage />} toolbar={<div className="agent-list-tools">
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
      {!id && !archived && <AgentThread key={threadId} listError={listError} fullPage />}
    </div>
  </main>
}
