import { type KeyboardEvent, type RefObject, useCallback, useLayoutEffect, useRef, useState } from 'react'
import { Dialog } from '../Dialog'
import { mac } from '../shortcuts'
import { actsOnOnePress } from '../onePress'
import { Ago } from '../Time'
import { Button, composing, Segmented } from '../ui'
import { clock, type NoteAnchor, type PublishedPage } from './pagesApi'
import { type NoteFilter, type NoteWrite, notesOffline, setNoteDraft, type ShownNote, shownNotes, useNoteDraft, useNoteWrites, usePageNotes, usePages } from './pagesQuery'

// The server's limit on a note's text, in characters (code points, as Python counts them). The count shows from `warnFrom`.
const maxNote = 4000
const warnFrom = 3600
const length = (text: string) => [...text].length

// The reader's notes on this page: `beside` the frame when it is wide enough (a region, before the frame in the DOM so
// Tab reaches it first), else a sheet. `here` reads where the reader is in the page now. Escape closes it, never the reader;
// focus goes back to `opener`. A switch between the two is not a close: the sheet gives no focus back, and a note
// being written keeps its caret (see `Composer`), and the notes resolved here stay (`kept`, see `shownNotes`).
// `viewing`: the earlier version a preview shows; a note still goes on the current version.
export function PageNotes({ page, beside, viewing, here, opener, onClose }: {
  page: PublishedPage; beside: boolean; viewing?: number; here: () => NoteAnchor; opener: RefObject<HTMLButtonElement | null>; onClose: () => void
}) {
  const field = useRef<HTMLTextAreaElement>(null)
  const caret = useRef<Caret>(null)
  // A switch keeps the field's caret while the field still has focus: when the old field leaves, the sheet has taken
  // focus out of it already. The sheet, when it leaves, reads whether it leaves for the panel or because the notes close.
  const shown = useRef(beside)
  if (shown.current !== beside) {
    shown.current = beside
    caret.current = caretOf(field.current)
  }
  // Cleared when the filter changes; the notes closing or another page unmounts this.
  const [kept, setKept] = useState<ReadonlySet<number>>(() => new Set())
  const notes = { page, viewing, here, field, caret, kept, setKept }
  if (!beside) return <Dialog open title="notes" closeLabel="close" className="page-notes-sheet flex max-h-[70dvh] flex-col [&_.page-notes-body]:-mx-[12px] [&_.page-notes-body]:border-y [&_.page-notes-body]:border-line-soft [&_.page-notes-body]:px-[12px] [&_.page-notes-body]:pt-[10px] [&_.page-note:last-child]:border-b-0" initialFocus={field}
    finalFocus={() => !shown.current && opener.current || false} onOpenChange={onClose}>
    {close => <><Notes {...notes} autoFocus={false} /><div className="actions flex flex-wrap items-center gap-1.5 justify-end mt-[10px]">{close}</div></>}
  </Dialog>
  const close = () => {
    onClose()
    opener.current?.focus()
  }
  return <section id="page-notes" className="row-start-1 col-start-2 flex min-h-0 flex-col border-l border-line-soft bg-canvas [&_.page-notes-body]:p-[12px] [&_.page-notes-body]:overscroll-contain" aria-labelledby="page-notes-title" onKeyDown={(event: KeyboardEvent) => {
    if (event.key !== 'Escape' || event.defaultPrevented || composing(event)) return
    // Handled here: the reader's own Escape (back to the library, or out of a preview) must not also run.
    event.preventDefault()
    event.stopPropagation()
    close()
  }}>
    <header className="flex h-[40px] flex-none items-center justify-between gap-[8px] border-b border-line-soft pr-[8px] pl-[12px]"><h2 id="page-notes-title" className="m-0 text-[13px]/[18px]">notes</h2>
      <Button className="ghost" title="close notes (esc)" onClick={close}>close</Button></header>
    <Notes {...notes} autoFocus />
  </section>
}

// The note field's selection and scroll, kept when the panel becomes a sheet or the sheet a panel with focus in the
// field, so typing goes on in the new field where it was.
type Caret = { start: number; end: number; direction: 'forward' | 'backward' | 'none'; scroll: number }
const caretOf = (field: HTMLTextAreaElement | null): Caret | null => field && document.activeElement === field
  ? { start: field.selectionStart, end: field.selectionEnd, direction: field.selectionDirection ?? 'none', scroll: field.scrollTop } : null
type NotesProps = {
  page: PublishedPage; viewing?: number; here: () => NoteAnchor; field: RefObject<HTMLTextAreaElement | null>; caret: RefObject<Caret | null>
  autoFocus: boolean
}
type Kept = { kept: ReadonlySet<number>; setKept: (kept: ReadonlySet<number>) => void }

// Where focus goes when the row that holds it leaves the list (deleted here, or changed elsewhere): the next row's first
// action, else the previous row's, else the filter. Rows report it as they leave; the list moves focus once the DOM is updated.
type Leaving = { next: Element | null; previous: Element | null }

function landing({ next, previous }: Leaving, filter: HTMLElement | null) {
  const row = [next, previous].find(row => row?.isConnected)
  return row?.querySelector<HTMLElement>('.actions button') ?? row?.querySelector<HTMLElement>('button') ?? filter?.querySelector<HTMLElement>('input:checked')
}

function Notes({ page, viewing, here, field, caret, autoFocus, kept, setKept }: NotesProps & Kept) {
  const notes = usePageNotes(page.id)
  const writes = useNoteWrites(page.id)
  const { online } = usePages(false)
  // A layout switch shows `open` again; `kept` is empty unless `open` was shown already.
  const [filter, setFilter] = useState<NoteFilter>('open')
  const show = (next: NoteFilter) => {
    setFilter(next)
    setKept(new Set())
  }
  const write = (change: NoteWrite) => {
    if ('resolve' in change && change.resolved && filter === 'open') setKept(new Set(kept).add(change.resolve.id))
    writes.mutate(change)
  }
  const filterRef = useRef<HTMLDivElement>(null)
  const leaving = useRef<Leaving>(null)
  const onLeave = useCallback((row: HTMLLIElement) => {
    leaving.current = { next: row.nextElementSibling, previous: row.previousElementSibling }
  }, [])
  useLayoutEffect(() => {
    const gone = leaving.current
    if (!gone) return
    leaving.current = null
    landing(gone, filterRef.current)?.focus()
  })
  const open = notes.data?.filter(note => note.status === 'open') ?? []
  const shown = shownNotes(notes.data ?? [], filter, kept)
  const resolved = (notes.data?.length ?? 0) - open.length
  return <div className="page-notes-body flex min-h-0 flex-1 flex-col gap-[10px] overflow-auto [&_p]:m-0">
    <Composer page={page} viewing={viewing} here={here} field={field} caret={caret} autoFocus={autoFocus} online={online} add={add => writes.mutate({ add })} />
    <div ref={filterRef}><Segmented label="show notes" name="page-notes-filter" value={filter} onChange={show}
      options={[{ value: 'open', label: 'open' }, { value: 'all', label: 'all' }]} /></div>
    {notes.isPending ? <p className="text-muted" role="status">loading notes…</p>
      : notes.isError && !notes.data ? <p role="alert">could not load the notes. <Button busy={notes.isFetching} disabled={!online} onClick={() => void notes.refetch()}>retry</Button></p>
      : <NoteList shown={shown} empty={filter === 'open' && resolved ? `no open notes. ${resolved} resolved under all.` : 'no notes yet.'}
        online={online} state={writes.state} write={write} onLeave={onLeave} />}
  </div>
}

function NoteList({ shown, empty, online, state, write, onLeave }: {
  shown: ShownNote[]; empty: string; online: boolean; state: ReturnType<typeof useNoteWrites>['state']; write: (write: NoteWrite) => void
  onLeave: (row: HTMLLIElement) => void
}) {
  if (!shown.length) return <p className="text-muted">{empty}</p>
  return <ol className="m-0 list-none p-0">{shown.map(note => <Note key={note.id} note={note} online={online} {...state(note.id)}
    write={write} onLeave={onLeave} />)}</ol>
}

// Where the note was written: the version, section, and video time. Nothing seeks or scrolls.
const anchorLine = (note: ShownNote) => [`v${note.version}`, note.section && `section ${note.section}`,
  note.media && note.at !== null && `${note.media} @ ${clock(note.at)}`].filter(Boolean).join(' · ')

// A touch screen has no ⌘↩.
const hint = () => matchMedia('(hover: none)').matches ? 'plain text.' : `plain text. ${mac() ? '⌘' : 'ctrl+'}↩ saves.`

// The composer reads where the reader is once, when it opens and after each save, so the anchor does not move while
// a playing video keeps reporting. Each part of it is a toggle, to leave it out.
function Composer({ page, viewing, here, field, caret, autoFocus, online, add }: NotesProps & {
  online: boolean; add: (add: Extract<NoteWrite, { add: unknown }>['add']) => void
}) {
  const draft = useNoteDraft(page.id)
  // A field that comes in place of one that had focus takes its focus, selection and scroll (see `PageNotes`).
  useLayoutEffect(() => {
    const element = field.current
    const kept = caret.current
    caret.current = null
    if (!element) return
    // Else a draft goes on where it ends.
    if (!kept) {
      element.setSelectionRange(element.value.length, element.value.length)
      element.scrollTop = element.scrollHeight
      return
    }
    element.setSelectionRange(kept.start, kept.end, kept.direction)
    element.focus({ preventScroll: true })
    element.scrollTop = kept.scroll
  }, [field, caret])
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
  const chip = (part: 'section' | 'media', label: string) => <button type="button" className="min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse max-w-full wrap-anywhere rounded-control border-0 px-[6px] py-[2px] bg-hover font-mono text-[12px]/[18px] text-muted cursor-pointer touch-manipulation aria-pressed:bg-selected aria-pressed:text-fg aria-[pressed=false]:line-through focus-visible:outline-2 focus-visible:outline-fg focus-visible:outline-offset-1" aria-pressed={keep[part]}
    title={keep[part] ? 'press to leave this out of the note' : 'press to add this to the note'}
    onClick={() => setKeep(keep => ({ ...keep, [part]: !keep[part] }))}>{label}</button>
  return <form className="page-notes-compose grid gap-[6px]" onSubmit={event => { event.preventDefault(); save() }}>
    <label className="sr-only" htmlFor="page-note-text">add a note</label>
    <textarea ref={field} id="page-note-text" data-primitive="" className="input box-border w-full min-h-[72px] font-sans text-[15px]/[24px] [@media(max-width:700px)]:text-[16px] pointer-coarse:text-[16px] resize-y rounded-control px-2 py-2 focus-visible:outline-2 focus-visible:outline-fg focus-visible:outline-offset-1" rows={3} placeholder="add a note" autoFocus={autoFocus} value={draft.text}
      aria-describedby="page-note-help" aria-invalid={over || undefined}
      onChange={event => setNoteDraft(page.id, { text: event.currentTarget.value, error: draft.error })}
      onKeyDown={event => { if (event.key === 'Enter' && (event.metaKey || event.ctrlKey) && !composing(event)) {
        event.preventDefault()
        // A held key saves once.
        if (!event.repeat) save()
      } }} />
    <div className="flex flex-wrap gap-[4px] font-mono text-[12px]/[18px]" role="group" aria-label="the note is about">
      {anchor.section && chip('section', `section ${anchor.section}`)}
      {anchor.media && chip('media', `${anchor.media.id} @ ${clock(anchor.media.t)}`)}
      {!anchor.section && !anchor.media && <span className="text-muted">whole page</span>}
    </div>
    {viewing !== undefined && <p className="text-[12px] text-fg">you are viewing v{viewing}. notes go on the current version, v{page.version}.</p>}
    {draft.error && <p className="form-error m-0 text-[12px] text-danger empty:hidden" role="alert">{draft.error}</p>}
    {!online && <p className="text-muted" role="status">{notesOffline}</p>}
    <div className="flex items-center justify-between gap-[8px]">
      <span id="page-note-help" className={`font-mono text-[12px]/[18px] tabular-nums ${over ? 'form-error text-danger' : 'text-muted'}`}>
        {count >= warnFrom ? `${count.toLocaleString()} / ${maxNote.toLocaleString()}${over ? ': too long to save' : ''}` : hint()}</span>
      <Button ref={actsOnOnePress} type="submit" className="primary" disabled={unsendable}>save</Button>
    </div>
  </form>
}

// One note: where, what, who and when, and its actions. A row that leaves the list with focus in it reports to `onLeave`;
// so does one deleted from it, with focus nowhere in particular (Safari's mouse press does not focus a button, and blurs
// the one that had focus). The meta line reserves space for the resolved label even when the note is open.
function Note({ note, online, pending, failure, write, onLeave }: {
  note: ShownNote; online: boolean; pending: boolean; failure?: string; write: (write: NoteWrite) => void; onLeave: (row: HTMLLIElement) => void
}) {
  const row = useRef<HTMLLIElement>(null)
  const wrote = useRef(false)
  // Only when the row unmounts: `onLeave` is stable.
  useLayoutEffect(() => () => {
    const element = row.current
    const active = document.activeElement
    if (element && (element.contains(active) || wrote.current && (!active || active.contains(element)))) onLeave(element)
  }, [onLeave])
  const resolved = note.status === 'resolved'
  const anchor = anchorLine(note)
  return <li ref={row} className={`page-note grid grid-cols-[minmax(0,1fr)] gap-[3px] border-t border-line-soft py-[10px] last:border-b [&_.button:focus-visible]:-outline-offset-2 ${note.pending ? 'opacity-60' : ''} ${resolved ? '[&_.page-note-text]:text-muted' : ''}`}
    aria-busy={note.pending || pending || undefined}>
    <p className="page-note-meta flex flex-wrap gap-x-[.35em] text-muted font-mono text-[12px]/[18px] min-h-[1.5em] tabular-nums wrap-anywhere [&>:not(.page-note-author,.page-note-anchor)]:flex-none">
      {!note.pending && note.author && <span className="page-note-author flex-[0_1_auto] min-w-0 wrap-anywhere" title={note.author}>{note.author}</span>}
      {!note.pending && <span>{note.author ? '· ' : ''}#{note.id}</span>}
      <span className="page-note-anchor min-w-0 wrap-anywhere" title={anchor}>{note.pending ? '' : '· '}{anchor}</span>
      {note.pending ? <span>· saving…</span> : <>
        <span>· <Ago iso={note.created_at} /></span>
        <span className="page-note-status aria-hidden:invisible" aria-hidden={!resolved || undefined}>· resolved</span>
      </>}
    </p>
    <NoteText body={note.body} />
    {failure && <p className="form-error m-0 text-[12px] text-danger empty:hidden" role="alert">{failure}</p>}
    {!note.pending && <NoteActions note={note} online={online} pending={pending} failed={!!failure} write={change => {
      if ('remove' in change) wrote.current = true
      write(change)
    }} />}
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
    <p ref={text} className={`page-note-text font-sans text-[15px]/[24px] whitespace-pre-wrap wrap-anywhere ${all ? '' : 'line-clamp-12 [line-clamp:12]'}`}>{body}</p>
    {/* Safari's mouse press does not focus a button; this one stays, so focus stays on it. */}
    {long && <Button compact className="ghost -ml-[11px] justify-self-start" aria-expanded={all} onClick={event => { event.currentTarget.focus(); setAll(!all) }}>{all ? 'show less' : 'show all'}</Button>}
  </>
}

// Resolve or reopen, and delete after one question in the row. A write on its way keeps focus on its button and ignores
// a second press. Resolve and reopen are one button that stays in place, so it is never `busy`: onePress re-arms a button
// once its busy state ends `failed`, and the second press of a double press would undo the first. `write` ignores it while its
// write is on its way (noteWriter). The question takes focus when it opens; keep, or Escape, gives it back to `delete…`.
function NoteActions({ note, online, pending, failed, write }: { note: ShownNote; online: boolean; pending: boolean; failed: boolean; write: (write: NoteWrite) => void }) {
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
  if (asking) return <div className="actions flex flex-wrap items-center gap-1.5 mt-[4px] [&>span]:text-muted [&>.button.ghost:first-child]:-ml-[11px]" onKeyDown={event => {
    if (event.key !== 'Escape' || composing(event)) return
    // Only the question closes, not the notes.
    event.preventDefault()
    event.stopPropagation()
    setAsk(false)
  }}>
    <span>delete this note?</span>
    <Button ref={keep} compact className="ghost" onClick={() => setAsk(false)}>keep</Button>
    <Button ref={actsOnOnePress} compact className="danger" busy={pending} failed={failed} disabled={!online} onClick={() => write({ remove: note })}>
      {pending ? 'deleting…' : 'delete'}</Button>
  </div>
  const resolved = note.status === 'resolved'
  const version = note.resolved_version !== null ? `in v${note.resolved_version}` : ''
  const resolver = note.resolved_by ? `by ${note.resolved_by}` : ''
  return <div className="actions flex flex-wrap items-center gap-1.5 page-note-controls mt-[4px] flex-nowrap [&>.button]:flex-none [&>.button.ghost:first-child]:-ml-[11px]">
    {/* Safari's mouse press does not focus a button, and blurs the one that had focus: the press keeps focus where it
        was, and the click (not an ignored one) puts it here. The button stays, so focus stays on it. */}
    <Button ref={actsOnOnePress} compact className="ghost" disabled={!online} onMouseDown={event => event.preventDefault()} onClick={event => {
      event.currentTarget.focus({ preventScroll: true })
      write({ resolve: note, resolved: !resolved })
    }}>
      {/* Both words take the same cell, so the button keeps the wider one's width and `delete…` does not move. */}
      <span className="inline-grid justify-items-start [&>*]:[grid-area:1/1] [&>[aria-hidden]]:invisible"><span>{resolved ? 'reopen' : 'resolve'}</span><span aria-hidden="true">{resolved ? 'resolve' : 'reopen'}</span></span>
    </Button>
    <Button ref={ask} compact className="ghost danger" busy={pending} disabled={!online} aria-label={`delete note ${note.id}…`}
      onClick={() => setAsk(true)}>delete…</Button>
    {resolved && (version || resolver) && <span className="flex gap-[.3em] min-w-0 ms-auto text-muted font-mono text-[12px]/[18px] whitespace-nowrap" title={[version, resolver].filter(Boolean).join(' ')}>
      {version && <span className="flex-none">{version}</span>}
      {resolver && <span className="wrap-anywhere">{version && ' '}{resolver}</span>}
    </span>}
  </div>
}
