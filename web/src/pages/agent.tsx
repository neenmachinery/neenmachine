import { useEffect, useRef, useState } from 'react'
import { ResizeHandle } from '../AppShell'
import { Ago } from '../Time'
import { ListDetail } from '../ListDetail'
import { Button, SearchField, StateMessage } from '../ui'
import { setUrlParams, useUrlParams, useUrlSearch } from '../urlParams'
import { AgentAccounts } from './AgentAccounts'
import { ApprovalCard } from './AgentApproval'
import { connectionFailure, type ConversationRow, listConversations } from './agentApi'
import { AgentThread } from './AgentThread'
import { useAgentSession } from './AgentSession'

// Preview excerpts can end inside a Markdown span, so strip its delimiters even if unpaired.
function plainPreview(text: string) {
  return text.replace(/^\s{0,3}(?:#{1,6}|>|[-+])(?=\s|$)\s*/gm, '')
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1').replace(/[*`~]|(?<!\w)_+|_+(?!\w)/g, '')
}

function dateGroup({ updated_at }: ConversationRow) {
  const at = +new Date(updated_at)
  const start = new Date()
  start.setHours(0, 0, 0, 0)
  if (at >= +start) return 'Today'
  start.setDate(start.getDate() - 1)
  if (at >= +start) return 'Yesterday'
  start.setDate(start.getDate() - 6)
  return at >= +start ? 'Previous 7 days' : 'Older'
}

export function Component() {
  const params = useUrlParams()
  const id = params.get('id')
  const archived = params.get('archived') === 'true'
  const q = (params.get('q') ?? '').trim().slice(0, 200)
  const [search, setSearch] = useUrlSearch({ drop: [], trim: true })
  const { version, changed, engine, statusError, checking, check, approvals, thread, id: threadId, draft, newConversation } = useAgentSession()
  const [list, setList] = useState<{ archived: boolean; q: string; rows: ConversationRow[] }>()
  const [listError, setListError] = useState('')
  const { create, creating, createError } = newConversation
  const workspace = useRef<HTMLDivElement>(null)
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

  function startConversation() {
    const from = selection.current
    void create(async (next) => {
      if (selection.current.id === from.id && selection.current.archived === from.archived) {
        await setUrlParams({ id: next, archived: null, tab: null, q: null }, { push: true })
      }
    })
  }

  const unavailable = engine === 'unavailable' || engine === 'connecting'
  const listed = list?.archived === archived && list.q === q
  const rows = listed ? list.rows.map((row) => ({ ...row, unavailable, needsApproval: row.pending_approvals > 0
    || approvals.pending.some((approval) => approval.conversation_id === row.id) })) : []

  const title = id && (thread.conversation?.id === id ? thread.conversation.title : rows.find((row) => row.id === id)?.title)
  return <main className={`agent${id ? ' agent-selected' : ''}`}>
    <title>{`${title ? `${title} · ` : ''}agent · neenmachine`}</title>
    <div className="agent-workspace" ref={workspace}>
      <ListDetail items={rows} title={(row) => <><span className="row-title">{row.title}</span><Ago iso={row.updated_at} /></>}
        group={dateGroup} href={() => null} backLabel="conversations"
        meta={(row) => <div className="agent-row-meta">
          <span className="agent-preview">{row.match ? row.match.snippet.map(({ text, hit }, i) => hit ? <mark key={i}>{plainPreview(text)}</mark> : plainPreview(text)) : plainPreview(row.preview) || 'no messages yet'}</span>
          {(row.needsApproval || row.running || row.unavailable) && <span className="agent-row-facts">
            {row.needsApproval && <span className="agent-needs">needs approval</span>}
            {row.running && !row.unavailable && <span>running</span>}{row.unavailable && <span>unavailable</span>}
          </span>}
        </div>} renderDetail={(_, dismiss) => <AgentThread key={threadId} listError={listError} fullPage onBack={dismiss} />} toolbar={<>
          <header className="agent-rail-bar"><h1>agent</h1>
            <Button busy={creating} disabled={draft.pendingDelivery?.conversation_id === null} onClick={startConversation}>new conversation</Button>
            {!id && <AgentAccounts />}
          </header>
          <div className="agent-list-tools">
            <div className="agent-actions" role="group" aria-label="conversation status">
              {['active', 'archived'].map((label) => <Button key={label} className="ghost" aria-pressed={(label === 'archived') === archived}
                onClick={() => void setUrlParams({ archived: label === 'archived' ? 'true' : null })}>{label}</Button>)}
            </div>
            <SearchField label="search conversations" placeholder="search conversations" value={search} onChange={(value) => setSearch(value.slice(0, 200))} />
            {createError && <p role="alert" className="agent-error">{createError}</p>}
            {archived && !id && statusError && <p className="agent-error" role="status">{statusError}</p>}
            {unavailable && <Button busy={checking} onClick={check}>retry connection</Button>}
          </div>
        </>}>
        {listError ? <StateMessage role="alert" message={listError} action={<Button onClick={changed}>retry list</Button>} />
          : !listed ? <StateMessage message="loading conversations…" />
          : !rows.length && <StateMessage message={q ? 'no matching conversations.' : archived ? 'no archived conversations.' : 'no conversations yet.'} />}
      </ListDetail>
      <ResizeHandle name="agent-rail" label="resize conversations" min={220} max={() => 340} edge="right"
        column={() => workspace.current?.querySelector('.list-column') ?? null} />
      {!id && !archived && <AgentThread key={threadId} listError={listError} fullPage />}
    </div>
    {!!(approvals.pending.length || approvals.readError || approvals.error) && <aside className="agent-tray" aria-labelledby="agent-tray-title">
      <div className="agent-tray-heading"><h2 id="agent-tray-title">needs approval <span>{approvals.pending.length || ''}</span></h2></div>
      {approvals.error && <p role="alert" className="agent-error">{approvals.error}</p>}
      {approvals.readError && <div className="agent-actions"><p role="alert" className="agent-error">{approvals.readError}</p><Button onClick={approvals.refresh}>retry</Button></div>}
      {approvals.pending.length > 0 && <div className="agent-tray-cards" role="region" aria-label="pending approval requests" tabIndex={0}>
        {approvals.pending.map((approval) => <ApprovalCard key={approval.id} approval={approval} approvals={approvals} />)}
      </div>}
    </aside>}
  </main>
}
