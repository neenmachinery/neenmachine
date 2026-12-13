import { useEffect, useRef, useState } from 'react'
import { ResizeHandle } from '../AppShell'
import { Ago } from '../Time'
import { ListDetail } from '../ListDetail'
import { Button, SearchField, StateMessage } from '../ui'
import { setUrlParams, useUrlParams, useUrlSearch } from '../urlParams'
import { AgentAccounts } from './AgentAccounts'
import { ApprovalCard } from './AgentApproval'
import { reportConnectionFailure, type ConversationRow, listConversations, plainPreview } from './agentApi'
import { AgentThread } from './AgentThread'
import { useAgentSession } from './AgentSession'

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
  const { version, changed, approvals, thread, id: threadId, composing, startConversation, newPending } = useAgentSession()
  const [list, setList] = useState<{ archived: boolean; q: string; rows: ConversationRow[] }>()
  const [listError, setListError] = useState('')
  const workspace = useRef<HTMLDivElement>(null)

  useEffect(() => {
    const ctrl = new AbortController()
    void listConversations(archived, q, ctrl.signal).then((rows) => {
      if (ctrl.signal.aborted) return
      setList({ archived, q, rows })
      setListError('')
    }, (cause) => {
      if (ctrl.signal.aborted) return
      reportConnectionFailure('list', cause)
      setListError('Could not load conversations.')
    })
    return () => ctrl.abort()
  }, [archived, q, version])

  const listed = list?.archived === archived && list.q === q
  const rows = listed ? list.rows.map((row) => ({ ...row, needsApproval: row.pending_approvals > 0
    || approvals.pending.some((approval) => approval.conversation_id === row.id) })) : []

  const title = id && (thread.conversation?.id === id ? thread.conversation.title : rows.find((row) => row.id === id)?.title)
  return <main className={`agent flex h-full w-full max-w-data mx-auto flex-col p-0 ${composing ? 'agent-draft' : ''} ${id || composing ? 'agent-selected [@media(max-width:700px)]:pb-[env(safe-area-inset-bottom)]' : ''}`}>
    <title>{`${title ? `${title} · ` : ''}agent · neenmachine`}</title>
    <div className={`relative grid min-h-0 flex-1 grid-cols-[minmax(0,1fr)] overflow-hidden
      [--agent-rail-w:clamp(220px,var(--agent-rail-width,264px),340px)] [@media(min-width:701px)]:grid-cols-[var(--agent-rail-w)_minmax(0,1fr)]
      [&>.list-detail]:min-h-0 [&>.list-detail]:min-w-0 [&>.list-detail]:grid-rows-[minmax(0,1fr)]
      [&_.list-column]:[--spacing-gutter:16px] [&_.list-column]:box-border [&_.list-column]:h-full [&_.list-column]:min-w-0 [&_.list-column]:overflow-auto [&_.list-column]:bg-canvas
      [&_.detail-panel]:flex [&_.detail-panel]:h-full [&_.detail-panel]:min-h-0 [&_.detail-panel]:min-w-0 [&_.detail-panel]:flex-1 [&_.detail-panel]:flex-col [&_.detail-panel]:overflow-hidden [&_.detail-panel]:border-0
      [&_.panel-body]:flex [&_.panel-body]:min-h-0 [&_.panel-body]:min-w-0 [&_.panel-body]:flex-1 [&_.panel-body]:flex-col [&_.panel-body]:p-0
      [&_.row_time]:flex-none [&_.row_time]:text-[11px] [&_.row_time]:font-normal [&_.row_time]:text-muted [&_.row_time]:whitespace-nowrap [&_.row_time]:tabular-nums
      [&_.group-label]:bg-canvas [&_.row]:block [&_.row>a]:min-h-target-pointer [&_.row>a]:justify-between [&_.row>a]:px-gutter [&_.row>a]:pt-[8px] [&_.row>a]:pb-[2px] [&_.row>a]:font-normal
      pointer-coarse:[&_.row>a]:min-h-target-coarse
      [@media(min-width:701px)]:[&>[role=separator]]:[inset-inline:calc(var(--agent-rail-w)_-_4px)_auto]
      [@media(min-width:701px)]:[&>.list-detail.open]:col-span-full [@media(min-width:701px)]:[&>.list-detail.open]:grid-cols-[var(--agent-rail-w)_minmax(0,1fr)]
      [@media(min-width:701px)]:[&_.list-detail.open>.detail-panel]:static [@media(min-width:701px)]:[&_.list-detail.open>.detail-panel]:[grid-area:1/2]
      [@media(min-width:701px)]:[&_.list-detail.open>.detail-panel]:w-auto [@media(min-width:701px)]:[&_.list-detail.open>.detail-panel]:shadow-none
      [@media(min-width:701px)]:[&_.list-column]:border-e [@media(min-width:701px)]:[&_.list-column]:border-line-soft
      [@media(max-width:700px)]:[&>.list-detail.open]:flex [@media(max-width:700px)]:[&>.list-detail.open]:flex-col [@media(max-width:700px)]:[&>.list-detail.open]:items-stretch
      [@media(max-width:700px)]:[&_.list-detail.open>.list-column]:hidden [@media(max-width:700px)]:[&_.detail-panel]:relative
      [@media(max-width:700px)]:[&_.detail-panel]:inset-auto [@media(max-width:700px)]:[&_.detail-panel]:w-full [@media(max-width:700px)]:[&_.detail-panel]:z-auto
      ${composing ? '[@media(max-width:700px)]:[&>.list-detail]:hidden' : '[@media(max-width:700px)]:[&>section]:hidden'}`} ref={workspace}>
      <ListDetail items={rows} title={(row) => <><span className="row-title wrap-anywhere">{row.title}</span><Ago iso={row.updated_at} /></>}
        group={dateGroup} href={() => null} backLabel="conversations"
        meta={(row) => <div className="agent-row-meta grid gap-[3px] px-gutter pb-[9px] text-muted">
          <span className="agent-preview wrap-anywhere text-[12px]/[18px]">{row.match ? row.match.snippet.map(({ text, hit }, i) => hit ? <mark className="bg-picked text-fg" key={i}>{plainPreview(text)}</mark> : plainPreview(text)) : plainPreview(row.preview) || 'no messages yet'}</span>
          {(row.needsApproval || row.running) && <span className="flex flex-wrap items-baseline gap-x-[12px] gap-y-[6px] font-mono text-[12px]/[18px] text-muted">
            {row.needsApproval && <span className="font-medium text-fg">needs approval</span>}
            {row.running && <span>running</span>}
          </span>}
        </div>} renderDetail={(_, dismiss) => <AgentThread key={threadId} fullPage onBack={dismiss} />} toolbar={<>
          <header className="agent-rail-bar flex min-h-[47px] items-center gap-[8px] px-gutter [@media(max-width:700px)]:justify-between"><h1 className="m-0 me-auto text-[18px]/[24px] [@media(max-width:700px)]:sr-only">agent</h1>
            <Button className="[@media(max-width:700px)]:-ml-[10px] [@media(min-width:701px)]:-mr-[10px]" aria-label="new conversation" disabled={newPending} onClick={startConversation}>new</Button>
            {!id && <AgentAccounts />}
          </header>
          <div className="grid gap-1.5 px-gutter py-1.5 [&_.search-field]:-mx-2 [&_.search-field]:w-auto [&_.search-field]:min-w-0">
            <div className="-ml-[10px] flex flex-wrap items-baseline gap-x-2 gap-y-1" role="group" aria-label="conversation status">
              {['active', 'archived'].map((label) => <Button key={label} className="ghost" aria-pressed={(label === 'archived') === archived}
                onClick={() => void setUrlParams({ archived: label === 'archived' ? 'true' : null })}>{label}</Button>)}
            </div>
            <SearchField label="search conversations" placeholder="search conversations" value={search} onChange={(value) => setSearch(value.slice(0, 200))} />
          </div>
        </>}>
        {listError ? <StateMessage role="alert" message={listError} action={<Button onClick={changed}>retry list</Button>} />
          : !listed ? <StateMessage message="loading conversations…" />
          : !rows.length && <StateMessage message={q ? 'no matching conversations.' : archived ? 'no archived conversations.' : 'no conversations yet.'} />}
      </ListDetail>
      <ResizeHandle name="agent-rail" label="resize conversations" min={220} max={() => 340} edge="right"
        column={() => workspace.current?.querySelector('.list-column') ?? null} />
      {!id && !archived && <AgentThread key={threadId} fullPage onBack={composing ? () => void setUrlParams({ tab: null }) : undefined} />}
    </div>
    {!!(approvals.pending.length || approvals.readError || approvals.error) && <aside className="flex-none border-t border-line-strong bg-canvas px-gutter py-[8px]" aria-labelledby="agent-tray-title">
      <div><h2 id="agent-tray-title" className="mx-0 mt-0 mb-[6px] text-[13px]">needs approval <span className="ms-[4px] text-muted">{approvals.pending.length || ''}</span></h2></div>
      {approvals.error && <p role="alert" className="m-0 wrap-anywhere text-[color:color-mix(in_srgb,var(--color-fg)_70%,var(--color-danger))]">{approvals.error}</p>}
      {approvals.readError && <div className="flex flex-wrap items-baseline gap-x-[12px] gap-y-[6px]"><p role="alert" className="m-0 wrap-anywhere text-[color:color-mix(in_srgb,var(--color-fg)_70%,var(--color-danger))]">{approvals.readError}</p><Button onClick={approvals.refresh}>retry</Button></div>}
      {approvals.pending.length > 0 && <div className="flex max-h-[30dvh] items-start gap-[8px] overflow-auto overscroll-contain [@media(max-width:700px)]:flex-col [@media(max-width:700px)]:items-stretch" role="region" aria-label="pending approval requests" tabIndex={0}>
        {approvals.pending.map((approval) => <ApprovalCard key={approval.id} approval={approval} approvals={approvals} />)}
      </div>}
    </aside>}
  </main>
}
