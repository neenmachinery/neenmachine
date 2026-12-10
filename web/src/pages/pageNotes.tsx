import { type KeyboardEvent, type RefObject, useCallback, useLayoutEffect, useRef, useState } from 'react'
import { Dialog } from '../Dialog'
import { mac } from '../shortcuts'
import { actsOnOnePress } from '../onePress'
import { Ago } from '../Time'
import { Button, composing, Segmented } from '../ui'
import { clock, type NoteAnchor, type PublishedPage } from './pagesApi'
import { type NoteWrite, notesOffline, setNoteDraft, type ShownNote, useNoteDraft, useNoteWrites, usePageNotes, usePages } from './pagesQuery'

// The server's limit on a note's text, in characters (code points, as Python counts them). The count shows from `warnFrom`.
const maxNote = 4000
const warnFrom = 3600
const length = (text: string) => [...text].length

// The reader's notes on this page: `beside` the frame when it is wide enough (a region, before the frame in the DOM so
// Tab reaches it first), else a sheet. `here` reads where the reader is in the page now. Escape closes it, never the reader;
// focus goes back to `opener`.
// `viewing`: the earlier version a preview shows; a note still goes on the current version.
export function PageNotes({ page, beside, viewing, here, opener, onClose }: {
  page: PublishedPage; beside: boolean; viewing?: number; here: () => NoteAnchor; opener: RefObject<HTMLButtonElement | null>; onClose: () => void
}) {
  const field = useRef<HTMLTextAreaElement>(null)
  if (!beside) return <Dialog open title="notes" closeLabel="close" className="page-notes-sheet" initialFocus={field}
    finalFocus={() => opener.current ?? false} onOpenChange={onClose}>
    {close => <><Notes page={page} viewing={viewing} here={here} field={field} autoFocus={false} /><div className="actions page-notes-close">{close}</div></>}
  </Dialog>
  const close = () => {
    onClose()
    opener.current?.focus()
  }
  return <section id="page-notes" className="page-notes" aria-labelledby="page-notes-title" onKeyDown={(event: KeyboardEvent) => {
    if (event.key !== 'Escape' || event.defaultPrevented || composing(event)) return
    // Handled here: the reader's own Escape (back to the library, or out of a preview) must not also run.
    event.preventDefault()
    event.stopPropagation()
    close()
  }}>
    <header className="page-notes-head"><h2 id="page-notes-title">notes</h2>
      <button type="button" className="button ghost" title="close notes (esc)" onClick={close}>close</button></header>
    <Notes page={page} viewing={viewing} here={here} field={field} autoFocus />
  </section>
}

// Where focus goes when the row that holds it leaves the list (deleted, or resolved under `open`): the next row, else
// the previous one, else the filter. Rows report it as they leave; the list moves focus once the DOM is updated.
type Leaving = { next: Element | null; previous: Element | null }

function Notes({ page, viewing, here, field, autoFocus }: {
  page: PublishedPage; viewing?: number; here: () => NoteAnchor; field: RefObject<HTMLTextAreaElement | null>; autoFocus: boolean
}) {
  const notes = usePageNotes(page.id)
  const writes = useNoteWrites(page.id)
  const { online } = usePages(false)
  const [filter, setFilter] = useState<'open' | 'all'>('open')
  const filterRef = useRef<HTMLDivElement>(null)
  const leaving = useRef<Leaving>(null)
  const onLeave = useCallback((row: HTMLLIElement) => {
    leaving.current = { next: row.nextElementSibling, previous: row.previousElementSibling }
  }, [])
  useLayoutEffect(() => {
    const gone = leaving.current
    if (!gone) return
    leaving.current = null
    const row = [gone.next, gone.previous].find(row => row?.isConnected)
    ;(row?.querySelector<HTMLElement>('button') ?? filterRef.current?.querySelector<HTMLInputElement>('input:checked'))?.focus()
  })
  const open = notes.data?.filter(note => note.status === 'open') ?? []
  const shown = filter === 'all' ? notes.data ?? [] : open
  const resolved = (notes.data?.length ?? 0) - open.length
  return <div className="page-notes-body">
    <Composer page={page} viewing={viewing} here={here} field={field} autoFocus={autoFocus} online={online} add={add => writes.mutate({ add })} />
    <div ref={filterRef}><Segmented label="show notes" name="page-notes-filter" value={filter} onChange={setFilter}
      options={[{ value: 'open', label: 'open' }, { value: 'all', label: 'all' }]} /></div>
    {notes.isPending ? <p className="muted" role="status">loading notes…</p>
      : notes.isError && !notes.data ? <p role="alert">could not load the notes. <Button busy={notes.isFetching} disabled={!online} onClick={() => void notes.refetch()}>retry</Button></p>
      : !shown.length ? <p className="muted">{filter === 'open' && resolved ? `no open notes. ${resolved} resolved under all.` : 'no notes yet.'}</p>
      : <ol className="page-notes-list">{shown.map(note => <Note key={note.id} note={note} online={online} {...writes.state(note.id)} write={writes.mutate}
        onLeave={onLeave} />)}</ol>}
  </div>
}

// Where the note was written: its id (what `nm-pages resolve` takes), the version, the section, and the video time, as
// plain text. Nothing seeks or scrolls.
const anchorLine = (note: ShownNote) => [!note.pending && `#${note.id}`, `v${note.version}`, note.section && `section ${note.section}`,
  note.media && note.at !== null && `${note.media} @ ${clock(note.at)}`].filter(Boolean).join(' · ')

// A touch screen has no ⌘↩.
const hint = () => matchMedia('(hover: none)').matches ? 'plain text.' : `plain text. ${mac() ? '⌘' : 'ctrl+'}↩ saves.`

// The composer reads where the reader is once, when it opens and after each save, so the anchor does not move while
// a playing video keeps reporting. Each part of it is a toggle, to leave it out.
function Composer({ page, viewing, here, field, autoFocus, online, add }: {
  page: PublishedPage; viewing?: number; here: () => NoteAnchor; field: RefObject<HTMLTextAreaElement | null>; autoFocus: boolean; online: boolean
  add: (add: Extract<NoteWrite, { add: unknown }>['add']) => void
}) {
  const draft = useNoteDraft(page.id)
  const [anchor, setAnchor] = useState(here)
  const [keep, setKeep] = useState({ section: true, media: true })
  // The server trims the text, then counts.
  const body = draft.text.trim()
  const count = length(body)
  const over = count > maxNote
  const unsendable = !body || over || !online
  const save = () => {
    if (unsendable) return
    add({ body, version: page.version, anchor: { section: keep.section ? anchor.section : null, media: keep.media ? anchor.media : null } })
    setAnchor(here())
    setKeep({ section: true, media: true })
  }
  const chip = (part: 'section' | 'media', label: string) => <button type="button" className="page-notes-chip" aria-pressed={keep[part]}
    title={keep[part] ? 'press to leave this out of the note' : 'press to add this to the note'}
    onClick={() => setKeep(keep => ({ ...keep, [part]: !keep[part] }))}>{label}</button>
  return <form className="page-notes-compose" onSubmit={event => { event.preventDefault(); save() }}>
    <label className="sr-only" htmlFor="page-note-text">add a note</label>
    <textarea ref={field} id="page-note-text" className="input" rows={3} placeholder="add a note" autoFocus={autoFocus} value={draft.text}
      aria-describedby="page-note-help" aria-invalid={over || undefined}
      onChange={event => setNoteDraft(page.id, { text: event.currentTarget.value, error: draft.error })}
      onKeyDown={event => { if (event.key === 'Enter' && (event.metaKey || event.ctrlKey) && !composing(event)) { event.preventDefault(); save() } }} />
    <div className="page-notes-anchor" role="group" aria-label="the note is about">
      {anchor.section && chip('section', `section ${anchor.section}`)}
      {anchor.media && chip('media', `${anchor.media.id} @ ${clock(anchor.media.t)}`)}
      {!anchor.section && !anchor.media && <span className="muted">whole page</span>}
    </div>
    {viewing !== undefined && <p className="page-notes-viewing">you are viewing v{viewing}. notes go on the current version, v{page.version}.</p>}
    {draft.error && <p className="form-error" role="alert">{draft.error}</p>}
    {!online && <p className="muted" role="status">{notesOffline}</p>}
    <div className="page-notes-actions">
      <span id="page-note-help" className={over ? 'page-notes-count form-error' : 'page-notes-count muted'}>
        {count >= warnFrom ? `${count.toLocaleString()} / ${maxNote.toLocaleString()}${over ? ': too long to save' : ''}` : hint()}</span>
      <Button ref={actsOnOnePress} type="submit" className="primary" disabled={unsendable}>save</Button>
    </div>
  </form>
}

// One note: where, what, who and when, and its actions. A row that leaves the list with focus in it reports to `onLeave`.
function Note({ note, online, pending, failure, write, onLeave }: {
  note: ShownNote; online: boolean; pending: boolean; failure?: string; write: (write: NoteWrite) => void; onLeave: (row: HTMLLIElement) => void
}) {
  const row = useRef<HTMLLIElement>(null)
  // Only when the row unmounts: `onLeave` is stable.
  useLayoutEffect(() => () => { if (row.current?.contains(document.activeElement)) onLeave(row.current) }, [onLeave])
  return <li ref={row} className={note.pending ? 'page-note pending' : 'page-note'} aria-busy={note.pending || pending || undefined}>
    <p className="page-note-meta">{anchorLine(note)}</p>
    <NoteText body={note.body} />
    <p className="page-note-meta">{note.pending ? 'saving…' : <>{note.author && <>{note.author} · </>}<Ago iso={note.created_at} /></>}</p>
    {note.status === 'resolved' && <p className="page-note-meta page-note-resolved">
      resolved{note.resolved_version !== null && ` in v${note.resolved_version}`}{note.resolved_by && ` by ${note.resolved_by}`}</p>}
    {failure && <p className="form-error" role="alert">{failure}</p>}
    {!note.pending && <NoteActions note={note} online={online} pending={pending} write={write} />}
  </li>
}

// A long note shows its first lines, and all of it on request.
function NoteText({ body }: { body: string }) {
  const text = useRef<HTMLParagraphElement>(null)
  const [long, setLong] = useState(false)
  const [all, setAll] = useState(false)
  useLayoutEffect(() => {
    const element = text.current
    if (element && !all) setLong(element.scrollHeight > element.clientHeight + 1)
  }, [body, all])
  return <>
    <p ref={text} className={all ? 'page-note-text' : 'page-note-text clamped'}>{body}</p>
    {long && <Button compact className="ghost page-note-more" aria-expanded={all} onClick={() => setAll(!all)}>{all ? 'show less' : 'show all'}</Button>}
  </>
}

// Resolve or reopen, and delete after one question in the row. A write on its way keeps focus on its button (`busy`
// ignores a second press). The question takes focus when it opens; keep, or Escape, gives it back to `delete…`.
function NoteActions({ note, online, pending, write }: { note: ShownNote; online: boolean; pending: boolean; write: (write: NoteWrite) => void }) {
  const [asking, setAsking] = useState(false)
  const moved = useRef(false)
  const keep = useRef<HTMLButtonElement>(null)
  const ask = useRef<HTMLButtonElement>(null)
  useLayoutEffect(() => {
    if (!moved.current) return
    moved.current = false
    ;(asking ? keep : ask).current?.focus()
  }, [asking])
  const setAsk = (on: boolean) => {
    moved.current = true
    setAsking(on)
  }
  if (asking) return <div className="actions page-note-ask" onKeyDown={event => {
    if (event.key !== 'Escape' || composing(event)) return
    // Only the question closes, not the notes.
    event.preventDefault()
    event.stopPropagation()
    setAsk(false)
  }}>
    <span>delete this note?</span>
    <Button ref={keep} compact className="ghost" onClick={() => setAsk(false)}>keep</Button>
    <Button ref={actsOnOnePress} compact className="danger" busy={pending} disabled={!online} onClick={() => write({ remove: note })}>
      {pending ? 'deleting…' : 'delete'}</Button>
  </div>
  const resolved = note.status === 'resolved'
  return <div className="actions">
    <Button ref={actsOnOnePress} compact className="ghost" busy={pending} disabled={!online}
      onClick={() => write({ resolve: note, resolved: !resolved })}>{resolved ? 'reopen' : 'resolve'}</Button>
    <Button ref={ask} compact className="ghost danger" busy={pending} disabled={!online} aria-label={`delete note ${note.id}…`}
      onClick={() => setAsk(true)}>delete…</Button>
  </div>
}
