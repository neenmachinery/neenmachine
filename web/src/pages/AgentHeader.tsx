import { useLayoutEffect, useRef, useState } from 'react'
import { Menu } from '../choices'
import { Button, Glyph, IconButton, Input } from '../ui'
import { AgentRefusal, type Conversation, readConversation, updateConversation } from './agentApi'

const date = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
export function AgentTime({ at }: { at: string }) {
  const timestamp = new Date(at)
  return <time dateTime={at}>{Number.isNaN(timestamp.valueOf()) ? at : date.format(timestamp)}</time>
}

export function ConversationHeading({ row, locked, saved, audit, setAudit, status }: {
  row: Conversation; locked: boolean; saved: (row: Conversation) => void; audit: boolean; setAudit: (on: boolean) => void; status: string
}) {
  const [title, setTitle] = useState<string>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const writing = useRef(false)
  const more = useRef<HTMLButtonElement>(null)
  const input = useRef<HTMLInputElement>(null)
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

  return <>
    <div className="agent-thread-heading">
      <h2 title={row.title}>{row.title}</h2>
      {row.archived_at && <span className="agent-status">archived</span>}
      <span className="agent-status" role="status">{status}</span>
      <Menu label="more conversation actions" trigger={<IconButton ref={more} aria-label="more conversation actions" title="more conversation actions"><Glyph name="more" /></IconButton>}>
        <button type="button" aria-current={!audit} onClick={() => setAudit(false)}>transcript</button>
        <button type="button" aria-current={audit} onClick={() => setAudit(true)}>audit</button>
        {!row.archived_at && <button type="button" disabled={busy || editing} onClick={() => setTitle(row.title)}>rename</button>}
        <button type="button" disabled={busy || editing || (locked && !row.archived_at)} onClick={() => void patch({ archived: !row.archived_at })}>{row.archived_at ? 'unarchive' : 'archive'}</button>
      </Menu>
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

