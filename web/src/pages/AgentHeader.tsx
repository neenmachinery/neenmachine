import { useLayoutEffect, useRef, useState } from 'react'
import { closePopups, Menu } from '../choices'
import { Button, Glyph, IconButton, NameField } from '../ui'
import { AgentAccounts } from './AgentAccounts'
import { AgentRefusal, type Conversation, readConversation, updateConversation } from './agentApi'

export function ThreadBack({ onBack }: { onBack: () => void }) {
  return <IconButton className="[@media(min-width:701px)]:hidden [@media(max-width:700px)]:inline-flex [@media(max-width:700px)]:justify-center [@media(max-width:700px)]:text-[18px]" aria-label="back to conversations" title="back to conversations (esc)" onClick={onBack}>
    <span aria-hidden="true">←</span>
  </IconButton>
}

export function ConversationHeading({ row, locked, saved, audit, setAudit, status, onBack, dock }: {
  onBack?: () => void; dock?: boolean; row: Conversation; locked: boolean; saved: (row: Conversation) => void; audit: boolean; setAudit: (on: boolean) => void; status: string
}) {
  const [title, setTitle] = useState<string>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const writing = useRef(false)
  const more = useRef<HTMLButtonElement>(null)
  const input = useRef<HTMLTextAreaElement>(null)
  const editing = title !== undefined

  useLayoutEffect(() => { if (editing) { input.current?.focus(); input.current?.select() } }, [editing])
  function closeRename() { setTitle(undefined); more.current?.focus() }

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

  const actions = (openAccounts: () => void) => <Menu label="more conversation actions" trigger={<IconButton ref={more} aria-label="more conversation actions" title="more conversation actions"><Glyph name="more" /></IconButton>}>
    <button type="button" aria-current={!audit} onClick={() => setAudit(false)}>transcript</button>
    <button type="button" aria-current={audit} onClick={() => setAudit(true)}>audit</button>
    {!row.archived_at && <button type="button" disabled={busy || editing} onClick={() => setTitle(row.title)}>rename</button>}
    <button type="button" disabled={busy || editing || (locked && !row.archived_at)} onClick={() => void patch({ archived: !row.archived_at })}>{row.archived_at ? 'unarchive' : 'archive'}</button>
    <button type="button" aria-haspopup="dialog" onClick={() => { closePopups(); openAccounts() }}>accounts and limits</button>
  </Menu>

  const state = <>{row.archived_at && <span className="text-[12px]/normal text-muted flex-none wrap-anywhere [.agent-dock-bar_&]:max-w-[4.25rem] [@media(max-width:700px)]:min-w-0 [@media(max-width:700px)]:max-w-[35%] [.agent-dock-bar_&]:[@media(max-width:700px)]:max-w-[4.25rem]">archived</span>}
    <span className="text-[12px]/normal text-muted flex-none wrap-anywhere [.agent-dock-bar_&]:max-w-[4.25rem] [@media(max-width:700px)]:min-w-0 [@media(max-width:700px)]:max-w-[35%] [.agent-dock-bar_&]:[@media(max-width:700px)]:max-w-[4.25rem]" title={status || undefined} role="status">{status}</span></>
  const moreControl = <AgentAccounts dock={dock} menu={{ opener: more, render: actions }} />
  return <>
    {dock ? <div className="row-start-1 flex items-center">{state}{moreControl}</div> : <div className="flex min-h-[47px] items-center gap-2 px-gutter [&>:is(.button,.icon-button)]:flex-none [@media(max-width:700px)]:pt-[env(safe-area-inset-top)] [@media(max-width:700px)]:ps-[max(4px,env(safe-area-inset-left))] [@media(max-width:700px)]:pe-[max(4px,env(safe-area-inset-right))]">
      {onBack && <ThreadBack onBack={onBack} />}
      <h2 className="m-0 min-w-0 flex-1 wrap-anywhere max-[700px]:line-clamp-2 max-[700px]:overflow-visible max-[700px]:contain-paint font-mono text-[16px]/[22px] font-normal" title={row.title}>{row.title}</h2>
      {state}
      {moreControl}
    </div>}
    {editing && <form className="col-span-full flex flex-wrap gap-[6px] px-gutter pb-[8px] [&>.input]:min-w-0 [&>.input]:flex-[1_1_12rem]" onSubmit={(event) => {
      event.preventDefault()
      if (title.trim() && title.trim() !== row.title) void patch({ title: title.trim() })
    }} onKeyDown={(event) => {
      if (event.key === 'Escape' && !busy) { event.stopPropagation(); closeRename() }
    }}>
      <NameField ref={input} aria-label="conversation title" value={title} maxLength={200} readOnly={busy} onChange={(event) => setTitle(event.target.value)} />
      <Button type="submit" className="primary" busy={busy} failed={!!error} disabled={!title.trim() || title.trim() === row.title}>save</Button>
      <Button busy={busy} onClick={closeRename}>cancel</Button>
    </form>}
    {error && <p className="m-0 wrap-anywhere text-[color:color-mix(in_srgb,var(--color-fg)_70%,var(--color-danger))] col-span-full px-gutter py-[8px]" role="alert">{error}</p>}
  </>
}

