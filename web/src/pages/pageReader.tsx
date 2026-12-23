import { useAgentContextRef } from '../AgentContextRef'
import { type ReactNode, type Ref, type RefObject, useEffect, useImperativeHandle, useLayoutEffect, useRef, useState } from 'react'
import { Link, useLocation, useNavigate, useParams } from 'react-router'
import { FrameLoading, HtmlFrame } from '../ArtifactPreview'
import { notice } from '../notice'
import { Time } from '../Time'
import { size } from '../size'
import { ariaKeys, shortcuts } from '../shortcuts'
import { buttonStyle, IconButton, iconButtonStyle, Button, focusLanding, Glyph, ignoreHotkey, Menu, Note, PageState } from '../ui'
import { setUrlParams } from '../urlParams'
import { copyText } from './artifactCommands'
import { useBridge } from './pageBridge'
import { PageHistory } from './pageHistory'
import { PageNotes } from './pageNotes'
import { seriesParts, seriesTitle } from './pageFilters'
import { Publication, RevokePublication } from './pagePublication'
import { PreviewStrip, usePreview } from './pagePreview'
import { type NoteAnchor, pageLink, type PublishedPage, versionViewUrl } from './pagesApi'
import { pagesOffline, recordStep, usePageNotes, usePages, usePageState, type LibraryState, type ReaderState } from './pagesQuery'

// Where back goes: the library entry the reader was opened from (with its search), else the library, focusing this page's row.
type Back = { to: string; state: LibraryState }

// Back to the library entry the reader was opened from, past any history the page's frame added (anchor jumps), so
// browser back afterwards leaves the library instead of re-entering the reader. A deep link replaces itself with the
// library. Without the Navigation API (or when that entry is gone, even mid-traversal) it opens the library as a new entry.
function leave(navigate: ReturnType<typeof useNavigate>, reader: ReaderState | null, back: Back) {
  const open = () => void navigate(back.to, { replace: !reader, state: back.state })
  const entry = reader?.entry && 'navigation' in window ? navigation.entries().find(entry => entry.key === reader.entry) : undefined
  if (!entry) return open()
  const { committed, finished } = navigation.traverseTo(entry.key)
  // An abort means the user navigated elsewhere meanwhile: do not push the library over that.
  committed?.catch((error: unknown) => { if (!(error instanceof DOMException && error.name === 'AbortError')) open() })
  // WebKit, after forward presses over the frame's stale entries, shows the library URL but keeps the reader's entry and
  // state: write the library state onto it, so the library still focuses this page's row.
  finished?.then(() => { if (navigation.currentEntry?.key !== entry.key) void navigate(back.to, { replace: true, state: back.state }) }, () => {})
}

// One published page, full width under one slim bar. The page runs in its sandboxed frame; this bar is the only app chrome.
export function Component() {
  const { id = '' } = useParams()
  const navigate = useNavigate()
  const location = useLocation()
  const reader = location.state as ReaderState | null
  const back: Back = { to: reader?.library ?? '/pages', state: { focus: id } }
  const { query, online } = usePages()
  const more = useRef<HTMLButtonElement>(null)
  const backButton = useRef<HTMLButtonElement>(null)
  const goBack = () => leave(navigate, reader, back)
  const [dialog, setDialog] = useState<{ action: 'history' | 'replace' | 'revoke'; page: PublishedPage }>()
  // A revocation drops the page from the list before its dialog closes and the route changes; the reader keeps it until then.
  const [held, setHeld] = useState<PublishedPage>()
  const [slow, setSlow] = useState(false)
  // `reload page` mounts a new frame: the page loads again from the start.
  const [reloads, setReloads] = useState(0)
  const listedPage = query.data?.find(page => page.id === id)
  const page = listedPage ?? held
  const published = !!listedPage
  useAgentContextRef('page', page?.id === id ? id : null, page?.title)
  const pageState = usePageState()
  const { asked, preview, shown, failed, toCurrent } = usePreview(id, page)
  // The page this reader recorded as opened: a reload, a replaced page, or a refetch is the same open.
  const recorded = useRef('')
  // The step control a series step used and the part it opened, and the series' step controls.
  const stepped = useRef<{ step: Step; to: string }>(null)
  const steps = useRef<HTMLElement>(null)
  // The notes beside the page, or a sheet where the page would get too narrow. Not in the URL: back never closes them.
  const [notesOpen, setNotesOpen] = useState(false)
  const notesButton = useRef<HTMLButtonElement>(null)
  const [body, setBody] = useState<HTMLDivElement | null>(null)
  const beside = useBeside(body)
  // Where the reader is in the current version's page (nm-bridge); a preview has no bridge: the whole page.
  const here = useRef<() => NoteAnchor>(null)

  // A series step keeps focus on the step control used, so Enter steps again. At an end of the series that control
  // is the inert `first part` or `last part` in its place: one more Enter does nothing, instead of stepping back.
  // It runs after the shell's landing (a layout effect) for the new route, so it wins.
  useEffect(() => {
    const target = stepped.current?.to === id && steps.current?.querySelector<HTMLElement>(`[data-step="${stepped.current.step}"]`)
    if (target) focusLanding(target)
  }, [id])

  useEffect(() => {
    if (!page || !online || recorded.current === id || asked !== undefined) return
    recorded.current = id
    const step = stepped.current?.to === id
    stepped.current = null
    void pageState.recordOpen(page, step)?.catch(() => {})
  }, [id, page, online, pageState, asked])

  useEffect(() => {
    // Keys pressed inside the page's frame never reach the app; shift+tab from the frame reaches the back control.
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'n' && !ignoreHotkey(event) && page) {
        event.preventDefault()
        if (notesOpen) notesButton.current?.focus()
        setNotesOpen(!notesOpen)
        return
      }
      // Escape in the notes closes them there (stopped before it reaches the window).
      if (event.key !== 'Escape' || ignoreHotkey(event)) return
      event.preventDefault()
      // Open notes close first, from anywhere in the app chrome.
      if (notesOpen) {
        notesButton.current?.focus()
        return setNotesOpen(false)
      }
      // Esc leaves a preview for the current version, not the reader.
      if (preview !== undefined) leavePreview()
      else goBack()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  })

  // The strip's controls go with the preview: focus lands on the page actions, which stay.
  function leavePreview() {
    if (more.current) focusLanding(more.current)
    toCurrent()
  }

  if (!page) return <Missing pending={query.isPending && online} online={online} error={query.isError} back={back} onBack={goBack}
    retry={<Button disabled={!online} busy={query.isFetching} onClick={() => void query.refetch()}>retry</Button>} />

  const close = () => {
    setDialog(undefined)
    if (listedPage) setHeld(undefined)
  }
  // A menu item gives focus to the menu button first, so a dialog it opens returns focus there.
  const open = (action: 'history' | 'replace' | 'revoke') => () => { more.current?.focus(); setHeld(page); setDialog({ action, page }) }
  // A page's place among its series' live parts, when the series has two or more.
  const reload = () => setReloads(count => count + 1)
  const parts = page.series ? seriesParts(query.data ?? [], page.series.slug) : []
  const at = parts.findIndex(part => part.id === page.id)
  const series = parts.length >= 2 && at >= 0 ? { parts, at, title: seriesTitle(parts) } : undefined
  return <main className="page-reader relative flex h-full w-full max-w-data mx-auto flex-col p-0 [@media(max-width:700px)]:pb-[env(safe-area-inset-bottom)]">
    <title>{`${page.title} · neenmachine`}</title>
    <ReaderBar title={page.title} onBack={goBack} backRef={backButton} cue={<FrameLoading slow={slow} />}
      label={series && <span className="wrap-anywhere font-mono text-2xs text-muted tabular-nums" title={series.title}>part {series.at + 1} of {series.parts.length} · {series.title}</span>}>
      {series && <SeriesNav {...series} reader={reader} navRef={steps} onStep={(step, to) => { stepped.current = { step, to }; recordStep(reader, to) }} />}
      {/* A sandboxed iframe can fire load for a blank or blocked document. Keep a way out even after load. */}
      {published && <a data-primitive="" data-ui="button" className={`${buttonStyle} button flex-none min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse max-[700px]:min-h-target-coarse max-[700px]:px-2`} href={page.url} target="_blank" rel="noopener noreferrer"><span className="max-[700px]:grid max-[700px]:text-start"><span className="text-muted">page blank?</span>{' '}<span>open live page</span></span></a>}
      <NotesButton id={page.id} open={notesOpen} beside={beside} buttonRef={notesButton} onToggle={() => setNotesOpen(!notesOpen)} />
      <PageActions page={page} online={online} series={series} more={more} open={open} onReload={reload} />
    </ReaderBar>
    {slow && <Note tone="warn" className="my-0 max-w-none mx-3" label="page is taking longer to load">
      <div className="flex flex-wrap items-center gap-2">{published && <p className="m-0">you can retry the reader or open the live page above.</p>}
        <Button tabIndex={0} onClick={() => { if (more.current) focusLanding(more.current); reload() }}>retry reader</Button></div>
    </Note>}
    {preview !== undefined && <PreviewStrip page={page} preview={preview} shown={shown} failed={failed} online={online} onLeave={leavePreview} />}
    {/* The frame keeps its parent and place whether the notes show or not: moving an iframe reloads its page. The notes
        come first in the DOM (Tab: bar, notes, frame) and show on the right. */}
    <div ref={setBody} className={`grid min-h-0 flex-1 [&>.html-preview-frame]:row-start-1 [&>.html-preview-frame]:col-start-1 [&>.html-preview-frame]:min-h-0 [&>.html-preview-frame]:flex-1 ${notesOpen && beside ? 'grid-cols-[minmax(0,1fr)_340px]' : 'grid-cols-[minmax(0,1fr)]'}`}>
      {notesOpen && <PageNotes key={page.id} page={page} beside={beside} viewing={preview} here={() => here.current?.() ?? { section: null, media: null }}
        opener={notesButton} onClose={() => setNotesOpen(false)} />}
      {/* Shift+tab from the frame lands here and goes on to the back control; tab from the bar shows it as a way out. */}
      <Button tabIndex={0} className="flex-none whitespace-nowrap absolute not-focus:size-px! not-focus:min-w-0! not-focus:min-h-0! not-focus:p-0 not-focus:overflow-hidden not-focus:[clip-path:inset(50%)] not-focus:border-0 focus:z-(--layer-header) focus:top-[6px] focus:left-1/2 focus:-translate-x-1/2 focus:bg-canvas pointer-coarse:focus:top-0 [@media(max-width:700px)]:focus:top-[env(safe-area-inset-top)] [@media(max-width:700px)]:text-(length:--text-sm)" onClick={goBack} onFocus={event => { if (!event.relatedTarget) backButton.current?.focus() }}>close page</Button>
      {/* Keyed on the shown version: a preview is a new frame, never a new entry in the frame's history that back walks. */}
      {preview === undefined ? <PageFrame key={`${page.id} ${page.updated_at} ${reloads}`} page={page} onSlow={setSlow} here={here} />
        : shown ? <HtmlFrame key={`${page.id} version ${preview} ${reloads}`} title={`${page.title}, version ${preview}`} src={versionViewUrl(page.id, preview)} onSlow={setSlow} />
        : <div className="html-preview-frame relative grid" />}
    </div>
    {dialog?.action === 'history' && <PageHistory page={page} onClose={close} onPreview={version =>
      void setUrlParams({ version: String(version) })} onRestored={() => { if (asked !== undefined) toCurrent() }} />}
    {dialog?.action === 'replace' && <Publication command={{ action: 'replace', page: dialog.page }} onClose={close} onSaved={() => {}} />}
    {dialog?.action === 'revoke' && <RevokePublication page={dialog.page} onClose={close} onRevoked={() => {
      notice.success('page revoked. its published link no longer works.')
      goBack()
    }} />}
  </main>
}

// The page's actions: its facts, the link, a reload, done, history, replace, and revoke. `open` starts a dialog.
function PageActions({ page, online, series, more, open, onReload }: {
  page: PublishedPage; online: boolean; series?: { parts: PublishedPage[]; at: number; title: string }; more: RefObject<HTMLButtonElement | null>
  open: (action: 'history' | 'replace' | 'revoke') => () => void; onReload: () => void
}) {
  const pageState = usePageState()
  return <Menu label="page actions" trigger={<IconButton ref={more}   aria-label="page actions" title="page actions"><Glyph name="more" /></IconButton>}
    note={<span className="grid max-w-[16rem] gap-[2px] [&>strong]:text-fg [&>strong]:font-medium [&_time]:whitespace-nowrap"><strong>{page.title}</strong>
      {/* The bar cuts the series' name on a phone, and touch has no tooltip: the menu shows it whole. */}
      {series && <span>part {series.at + 1} of {series.parts.length} · {series.title}</span>}
      <span className="wrap-anywhere select-all" title={page.url}>{page.url}</span>
      <span className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-2 border-t border-line-soft pt-1 [&>span:nth-child(even)]:text-fg">
        <span>updated</span><span><Time iso={page.updated_at} /></span>
        <span>version</span><span>{page.version}</span>
        <span>files</span><span>{page.file_count} · {size(page.size)}</span>
      </span>
      {!online && <span>offline. reconnect to mark done, open history, replace, or revoke this page.</span>}</span>}>
    <button type="button" onClick={() => void copyText(page.url, 'cannot copy here. open this menu again and select the link under the actions.')}>copy link</button>
    <button type="button" onClick={onReload}>reload page</button>
    <button type="button" disabled={!online} onClick={() => pageState.mutate({ page, change: { done: !page.done_at } }, {
      // One notice per page's done state: a newer result replaces the previous one.
      onSuccess: () => notice.success(page.done_at ? 'marked not done.' : 'marked done.', { id: `page-done-${page.id}` }),
      onError: () => notice.error(page.done_at ? 'could not mark the page not done. try again.' : 'could not mark the page done. try again.', { id: `page-done-${page.id}` }),
    })}>
      {page.done_at ? 'mark not done' : 'mark done'}</button>
    <button type="button" disabled={!online} onClick={open('history')}>history…</button>
    <button type="button" disabled={!online} onClick={open('replace')}>replace…</button>
    <button type="button" className="danger" disabled={!online} onClick={open('revoke')}>revoke…</button>
  </Menu>
}

// The notes button, with the count of open notes.
function NotesButton({ id, open, beside, buttonRef, onToggle }: {
  id: string; open: boolean; beside: boolean; buttonRef: Ref<HTMLButtonElement>; onToggle: () => void
}) {
  const notes = usePageNotes(id)
  const count = notes.data?.filter(note => note.status === 'open').length ?? 0
  return <Button ref={buttonRef}  className="page-reader-notes flex-none whitespace-nowrap [@media(max-width:700px)]:text-(length:--text-sm) [@media(max-width:700px)]:px-[8px] [@media(max-width:700px)]:py-0 [@media(max-width:700px)]:[background:none] [@media(max-width:700px)]:text-muted" aria-expanded={open} aria-controls={open && beside ? 'page-notes' : undefined}
    aria-label={count ? `notes, ${count} open` : 'notes'} title="notes (n)" aria-keyshortcuts={ariaKeys(shortcuts.pages.notes)}
    onClick={event => { event.currentTarget.focus({ preventScroll: true }); onToggle() }}>
    notes{count > 0 && <span className="ml-[6px] text-muted tabular-nums">{count}</span>}</Button>
}

// The notes show beside the page while the page keeps at least `frameMin` px next to their `notesWidth` px column
// (page-reader.css); in a narrower reader (a phone, a tablet, a window with the sidebar or the agent dock) they open as a sheet.
const notesWidth = 340
const frameMin = 480
function useBeside(body: HTMLElement | null) {
  const [beside, setBeside] = useState(false)
  useLayoutEffect(() => {
    if (!body) return
    const measure = () => setBeside(body.clientWidth >= notesWidth + frameMin)
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(body)
    return () => observer.disconnect()
  }, [body])
  return beside
}

type Step = 'previous' | 'next'

// The previous and next parts. A part replaces the reader's entry, so back still leaves for the library the reader
// was opened from. A missing part keeps its place, dimmed: an inert control named `first part` or `last part`, out of
// the Tab order, where a step's focus stays at an end of the series.
function SeriesNav({ parts, at, title, reader, navRef, onStep }: {
  parts: PublishedPage[]; at: number; title: string; reader: ReaderState | null; navRef: Ref<HTMLElement>; onStep: (step: Step, to: string) => void
}) {
  const step = (part: PublishedPage | undefined, name: Step) => part
    ? <Link data-primitive="" data-ui="icon-button" className={`${iconButtonStyle} icon-button`} to={pageLink(part.id)} replace state={reader} data-step={name}
      // A modified click opens a new tab and leaves this reader where it is.
      onClick={event => { if (event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) onStep(name, part.id) }}
      aria-label={`${name} part: ${part.title}`} title={`${name} part: ${part.title}`}><Glyph name="chevron" /></Link>
    : <span className="icon-button cursor-default hover:[background:none] hover:text-muted [&_.glyph]:opacity-[.35]" role="link" aria-disabled="true" tabIndex={-1} data-step={name} aria-label={name === 'next' ? 'last part' : 'first part'}
      title={name === 'next' ? 'last part' : 'first part'}><Glyph name="chevron" /></span>
  return <nav ref={navRef} className="flex flex-none items-center [&>:first-child_.glyph]:[scale:-1_1]" aria-label={`series: ${title}`}>
    {step(parts[at - 1], 'previous')}{step(parts[at + 1], 'next')}
  </nav>
}

// One open of the page: its frame, with the nm-bridge that resumes the page where it was left.
function PageFrame({ page, onSlow, here }: { page: PublishedPage; onSlow: (slow: boolean) => void; here: Ref<() => NoteAnchor> }) {
  const { here: read, ...bridge } = useBridge(page)
  useImperativeHandle(here, () => read, [read])
  return <HtmlFrame title={page.title} onSlow={onSlow} {...bridge} />
}

// The way back is a button with tabIndex 0: Safari's default Tab skips links and buttons without one. It is the page's
// landing, so the first key acts on it and Tab goes on to the page's actions (the heading after it would skip it).
// `cue` is a slow frame's FrameLoading, on the bar's bottom edge.
// `label`: a small line under the title (a series part's place and its series).
function ReaderBar({ title, label, onBack, backRef, loading, cue, children }: {
  title: string; label?: ReactNode; onBack: () => void; backRef?: Ref<HTMLButtonElement>; loading?: boolean; cue?: ReactNode; children?: ReactNode
}) {
  return <header className="page-reader-bar relative box-border flex min-h-[52px] min-w-0 flex-none flex-wrap items-center gap-1 border-b border-line-soft bg-toolbar px-3 py-1 [&>.frame-loading]:inset-x-0 [&>.frame-loading]:-bottom-px [&_.icon-button]:flex-none max-[700px]:pt-[max(4px,env(safe-area-inset-top))] max-[700px]:ps-[max(12px,env(safe-area-inset-left))] max-[700px]:pe-[max(12px,env(safe-area-inset-right))] max-[700px]:[&_button]:min-h-target-coarse max-[700px]:[&_button]:min-w-target-coarse">
    <Button ref={backRef}  tabIndex={0} data-landing className="ghost flex-none whitespace-nowrap [@media(max-width:700px)]:text-(length:--text-sm)" aria-label="back to pages" title="back to pages (esc)" onClick={onBack}><span aria-hidden="true">←</span>pages</Button>
    <div className="mx-1.5 flex min-w-0 flex-1 flex-col justify-center max-[700px]:order-first max-[700px]:basis-full">
      {loading ? <p className="text-muted m-0 wrap-anywhere font-mono text-md font-normal" role="status">{title}</p> : <h1 className="m-0 wrap-anywhere font-mono text-md font-normal" title={title}>{title}</h1>}{label}</div>
    {children}
    {cue}
  </header>
}

// The list is still loading, or this page is not in it.
function Missing({ pending, online, error, back, onBack, retry }: { pending: boolean; online: boolean; error: boolean; back: Back; onBack: () => void; retry: ReactNode }) {
  if (pending) return <PendingReader key={back.state.focus} onBack={onBack} />
  const message = !online ? `${pagesOffline} this page is not in the saved results.`
    : error ? 'could not load this page.' : 'the link is wrong, or the page is no longer published.'
  return <PageState title={error || !online ? 'page unavailable' : 'page not found'} page="pages" role={error ? 'alert' : undefined} message={message}
    action={<div className="actions flex flex-wrap items-center gap-1.5">{error && retry}<Link data-primitive="" data-ui="button" className={`${buttonStyle} button min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`} to={back.to}>back to pages</Link></div>} />
}

// The publication request can stall before an iframe exists. Reloading the route can start a fresh request even
// while the initial query is in flight; the original request can still finish if the reader chooses to wait.
function PendingReader({ onBack }: { onBack: () => void }) {
  const [slow, setSlow] = useState(false)
  useEffect(() => {
    const timer = window.setTimeout(() => setSlow(true), 8_000)
    return () => window.clearTimeout(timer)
  }, [])
  return <main className="page-reader relative flex h-full w-full max-w-data mx-auto flex-col p-0 [@media(max-width:700px)]:pb-[env(safe-area-inset-bottom)]" aria-busy={!slow || undefined}>
    <title>pages · neenmachine</title>
    <ReaderBar title="loading page…" onBack={onBack} loading cue={<FrameLoading slow={slow} />} />
    {slow && <Note tone="warn" className="mx-3" label="page details are taking longer to load">
      <Button tabIndex={0} onClick={() => window.location.reload()}>retry reader</Button>
    </Note>}
  </main>
}
