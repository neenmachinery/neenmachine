import { type KeyboardEvent, type RefObject, useLayoutEffect, useRef, useState } from 'react'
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

// The reader's notes on this page: beside the frame on a desktop (a region, before the frame in the DOM so Tab reaches
// it first), a sheet on a phone. `here` reads where the reader is in the page now. Escape closes it, never the reader;
// focus goes back to `opener`.
export function PageNotes({ page, desktop, here, opener, onClose }: {
  page: PublishedPage; desktop: boolean; here: () => NoteAnchor; opener: RefObject<HTMLButtonElement | null>; onClose: () => void
}) {
  const field = useRef<HTMLTextAreaElement>(null)
  if (!desktop) return <Dialog open title="notes" closeLabel="close" className="page-notes-sheet" initialFocus={field}
    finalFocus={() => opener.current ?? false} onOpenChange={onClose}>
    {close => <><Notes page={page} here={here} field={field} autoFocus={false} /><div className="actions page-notes-close">{close}</div></>}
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
    <Notes page={page} here={here} field={field} autoFocus />
  </section>
}

function Notes({ page, here, field, autoFocus }: { page: PublishedPage; here: () => NoteAnchor; field: RefObject<HTMLTextAreaElement | null>; autoFocus: boolean }) {
  const notes = usePageNotes(page.id)
  const writes = useNoteWrites(page.id)
  const { online } = usePages(false)
  const [filter, setFilter] = useState<'open' | 'all'>('open')
  const filterRef = useRef<HTMLDivElement>(null)
  const shown = notes.data?.filter(note => filter === 'all' || note.status === 'open') ?? []
  const resolved = (notes.data?.length ?? 0) - (notes.data?.filter(note => note.status === 'open').length ?? 0)
  return <div className="page-notes-body">
    <Composer page={page} here={here} field={field} autoFocus={autoFocus} online={online} add={add => writes.mutate({ add })} />
    <div ref={filterRef}><Segmented label="show notes" name="page-notes-filter" value={filter} onChange={setFilter}
      options={[{ value: 'open', label: 'open' }, { value: 'all', label: 'all' }]} /></div>
    {notes.isPending ? <p className="muted" role="status">loading notes…</p>
      : notes.isError && !notes.data ? <p role="alert">could not load the notes. <Button busy={notes.isFetching} disabled={!online} onClick={() => void notes.refetch()}>retry</Button></p>
      : !shown.length ? <p className="muted">{filter === 'open' && resolved ? `no open notes. ${resolved} resolved under all.` : 'no notes yet.'}</p>
      : <ol className="page-notes-list">{shown.map(note => <Note key={note.id} note={note} online={online} {...writes.state(note.id)} write={writes.mutate}
        landing={() => filterRef.current?.querySelector<HTMLInputElement>('input:checked')} />)}</ol>}
  </div>
}

// Where the note was written: the version, the section, and the video time, as plain text. Nothing seeks or scrolls.
const anchorLine = (note: { version: number; section: string | null; media: string | null; at: number | null }) =>
  [`v${note.version}`, note.section && `section ${note.section}`, note.media && note.at !== null && `${note.media} @ ${clock(note.at)}`].filter(Boolean).join(' · ')

// The composer reads where the reader is once, when it opens and after each save, so the anchor does not move while
// a playing video keeps reporting. Each part of it is a toggle, to leave it out.
function Composer({ page, here, field, autoFocus, online, add }: {
  page: PublishedPage; here: () => NoteAnchor; field: RefObject<HTMLTextAreaElement | null>; autoFocus: boolean; online: boolean
  add: (add: Extract<NoteWrite, { add: unknown }>['add']) => void
}) {
  const draft = useNoteDraft(page.id)
  const [anchor, setAnchor] = useState(here)
  const [keep, setKeep] = useState({ section: true, media: true })
  const count = length(draft.text)
  const blank = !draft.text.trim()
  const over = count > maxNote
  const save = () => {
    if (blank || over || !online) return
    add({
      body: draft.text.trim(), version: page.version,
      anchor: { section: keep.section ? anchor.section : null, media: keep.media ? anchor.media : null },
    })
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
    <div className="page-notes-anchor" aria-label="the note is about">
      {anchor.section && chip('section', `section ${anchor.section}`)}
      {anchor.media && chip('media', `${anchor.media.id} @ ${clock(anchor.media.t)}`)}
      {!anchor.section && !anchor.media && <span className="muted">whole page</span>}
    </div>
    {draft.error && <p className="form-error" role="alert">{draft.error}</p>}
    {!online && <p className="muted" role="status">{notesOffline}</p>}
    <div className="page-notes-actions">
      <span id="page-note-help" className={over ? 'page-notes-count form-error' : 'page-notes-count muted'}>
        {count >= warnFrom ? `${count.toLocaleString()} / ${maxNote.toLocaleString()}${over ? ': too long to save' : ''}` : `plain text. ${mac() ? '⌘' : 'ctrl+'}↩ saves.`}</span>
      <Button ref={actsOnOnePress} type="submit" className="primary" disabled={blank || over || !online}>save</Button>
    </div>
  </form>
}

// One note: where, what, who and when, and resolve or reopen, and delete after one question. A row that leaves the list
// with focus in it (deleted, or resolved under `open`) hands focus to `landing`.
function Note({ note, online, pending, failure, write, landing }: {
  note: ShownNote; online: boolean; pending: boolean; failure?: string; write: (write: NoteWrite) => void; landing: () => HTMLElement | null | undefined
}) {
  const [asking, setAsking] = useState(false)
  const row = useRef<HTMLLIElement>(null)
  useLayoutEffect(() => () => { if (row.current?.contains(document.activeElement)) landing()?.focus() }, [landing])
  const resolved = note.status === 'resolved'
  return <li ref={row} className={note.pending ? 'page-note pending' : 'page-note'} aria-busy={note.pending || pending || undefined}>
    <p className="page-note-meta">{anchorLine(note)}</p>
    <p className="page-note-text">{note.body}</p>
    <p className="page-note-meta">{note.pending ? 'saving…' : <>{note.author && <>{note.author} · </>}<Ago iso={note.created_at} /></>}</p>
    {resolved && <p className="page-note-meta page-note-resolved">resolved{note.resolved_version !== null && ` in v${note.resolved_version}`}{note.resolved_by && ` by ${note.resolved_by}`}</p>}
    {failure && <p className="form-error" role="alert">{failure}</p>}
    {!note.pending && (asking ? <div className="actions page-note-ask">
      <span>delete this note?</span>
      <Button compact className="ghost" autoFocus onClick={() => setAsking(false)}>keep</Button>
      <Button ref={actsOnOnePress} compact className="danger" busy={pending} disabled={!online || pending} onClick={() => write({ remove: note })}>
        {pending ? 'deleting…' : 'delete'}</Button>
    </div> : <div className="actions">
      <Button ref={actsOnOnePress} compact className="ghost" busy={pending} disabled={!online || pending}
        onClick={() => write({ resolve: note, resolved: !resolved })}>{resolved ? 'reopen' : 'resolve'}</Button>
      <Button compact className="ghost danger" disabled={!online || pending} aria-label={`delete note ${note.id}…`} onClick={() => setAsking(true)}>delete…</Button>
    </div>)}
  </li>
}
