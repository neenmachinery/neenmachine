import { type FormEvent, useEffect, useId, useRef, useState } from 'react'
import { useNavigate } from 'react-router'
import { UnknownWrite } from '../api'
import { Dialog } from '../Dialog'
import { holdFocusForWrite, useFocusWhen, useUnknownResult } from '../formWrite'
import { Time } from '../Time'
import { notice } from '../notice'
import { Input, Button, focusLanding, Note, RadioGroup, readingStyle } from '../ui'
import { ArtifactRefusal } from './artifactCommands'
import { api, type Crumb } from './artifactsApi'
import { pageLink, type PageSource, type PublishedPage, type SourceKind } from './pagesApi'
import { pagesOffline, usePageNotes, usePages, usePageWrite } from './pagesQuery'
import { usePublicationDraft } from './publicationDraft'
import { PublicationFile, PublicationSource } from './publicationSource'

export { canPublish } from './publicationSource'

type Command = { action: 'publish'; kind?: never } | { action: 'publish'; kind: SourceKind; source: Crumb } |
  { action: 'replace'; page: PublishedPage }

const sourceKinds = [{ value: 'upload', label: 'upload file' }, { value: 'artifact', label: 'artifact' }, { value: 'folder', label: 'folder' }]

// The publishing rules, folded. A replace also says what it keeps: the link, the page's history, and its title.
function PublishLimits({ replace }: { replace: boolean }) {
  return <details className="text-muted [&>summary]:w-fit [&>summary]:content-center [&>summary]:cursor-pointer [&_p]:text-base/[1.6]">
    <summary>publishing limits</summary>
    {replace && <p>the published link stays the same. a page.json title in the new files renames the page. the current version stays in history, which keeps the newest 20 versions.</p>}
    <pre className="my-2 border p-3 whitespace-pre-wrap wrap-anywhere font-mono text-xs/[1.6]"><code>{'page.zip / folder\n├── index.html  (required)\n└── assets/     (use relative paths)'}</code></pre>
    <p>you can also publish a standalone HTML file.</p>
    <p>no authored <code>&lt;base&gt;</code>, direct workers (including module workers), forms, popups, persistent storage, or server router fallback.</p>
    <p>external loads are limited to scripts and styles from cdn.jsdelivr.net, unpkg.com, cdnjs.cloudflare.com, and esm.sh.</p>
  </details>
}

// Server messages may lack a final period ("invalid ZIP archive"); the draft note follows as its own sentence.
const sentence = (text: string) => /[.!?]$/.test(text) ? text : `${text}.`

// Keep the dialog top fixed and bounded inside short desktop viewports; the new-page flow holds one desktop height
// across steps, while the phone sheet stays content-sized and wraps its footer in DOM order.
const publicationDialog = `publication wrap-anywhere [&_.choice-trigger]:mb-[10px] [&_:is(p,details)]:m-0 [&_:is(p,details)]:mb-[10px]
      [&_.input]:box-border [&_.input]:w-full [&_.input]:min-w-0 [&_.choice-fieldset-items]:mb-[8px]
      [&_.choice-fieldset_legend]:absolute [&_.choice-fieldset_legend]:size-px [&_.choice-fieldset_legend]:overflow-hidden [&_.choice-fieldset_legend]:[clip-path:inset(50%)] [&_.choice-fieldset_legend]:whitespace-nowrap
      [&_.form-error]:mt-[8px] [&_.form-error]:mb-[12px] [&_.form-error>:last-child]:mb-0 [&_.publication-status+.actions]:[--error-row:0px] [&_:is(.button:not([data-primitive]),.input,summary)]:min-h-(--spacing-target-coarse) [&_:is(.button:not([data-primitive]),.input,summary)]:min-w-(--spacing-target-coarse)
      [@media(min-width:701px)]:mt-[min(12vh,96px)] [@media(min-width:701px)]:max-h-[calc(100dvh-min(12vh,96px)-16px)] [@media(max-width:700px)]:[&_form>.actions>.button]:flex-[1_1_auto] [@media(max-width:700px)]:[&_form>.actions>.button]:whitespace-nowrap [@media(max-width:700px)]:[&_form>.actions>.button.primary]:basis-full
      [@media(max-width:700px)]:[&_:is(.input,.choice-input)]:text-input-touch pointer-coarse:[&_:is(.input,.choice-input)]:text-input-touch`
const newPublicationDesktop = '[@media(min-width:701px)]:h-[460px]'

export function RevokePublication({ page, onClose, onRevoked }: {
  page: PublishedPage; onClose: () => void; onRevoked: () => void
}) {
  const { online } = usePages(false)
  const write = usePageWrite()
  const notes = usePageNotes(page.id).data?.length
  const { blocked, errorRef } = useUnknownResult<HTMLParagraphElement>(write.error)
  return <Dialog open title={`revoke ${page.title}?`} intent="danger" busy={write.isPending} className={publicationDialog} onOpenChange={onClose}
    description={`the published link will stop working, and the page is deleted with every version in its history${
      notes === undefined ? ' and its notes' : notes ? `. its ${notes} ${notes === 1 ? 'note is' : 'notes are'} deleted too` : ''}. revocation is irreversible.`}>
    {(cancel, complete) => <form onSubmit={event => {
      event.preventDefault()
      write.mutate({ revoke: page }, { onSuccess: () => complete(onRevoked) })
    }}>
      {!online && <Note role="status" className="my-2">{pagesOffline}</Note>}
      {write.error && <p ref={errorRef} tabIndex={-1} className="form-error m-0 text-(length:--text-2xs) text-danger empty:hidden" role="alert">{write.error.message}</p>}
      <div className="actions flex flex-wrap items-center gap-1.5">{cancel}<Button type="submit" className="danger" busy={write.isPending} failed={write.isError}
        disabled={!online || blocked}>{write.isPending ? 'revoking…' : 'revoke page'}</Button></div>
    </form>}
  </Dialog>
}

type SavedPublication = { note?: string; open: () => Promise<void> }

export function Publication({ command, onClose, onSaved }: {
  command: Command; onClose: () => void; onSaved?: (page: PublishedPage) => void | Promise<SavedPublication | void>
}) {
  const navigate = useNavigate()
  const replace = command.action === 'replace' ? command.page : undefined
  const seed = command.action === 'publish' && command.kind ? command : undefined
  const { query, online } = usePages(!!replace)
  const server = replace && query.data?.find(page => page.id === replace.id)
  const write = usePageWrite()
  // Keep the same dialog busy after the write succeeds while `onSaved` finishes (e.g. a kept slow search).
  // `closing` keeps the dialog locked through its exit transition while releasing the router blocker for navigation.
  const [phase, setPhase] = useState<'idle' | 'finishing' | 'closing'>('idle')
  const saving = useRef(false)
  const busy = write.isPending || phase !== 'idle'
  const blockNavigation = write.isPending || phase === 'finishing'
  const { draft, dirty, stale, navigation, edit, flush, clear } = usePublicationDraft(
    replace ? `replace:${replace.id}` : seed ? `${seed.kind}:${seed.source.id}` : 'new',
    replace ? server?.updated_at ?? replace.updated_at : 'new',
    { kind: seed?.kind ?? 'upload', source: seed?.source.id ?? '', name: seed?.source.name ?? '', title: '', step: 1 }, blockNavigation)
  const [closeForHistory, setCloseForHistory] = useState(false)
  const cleanHistory = navigation.state === 'blocked' && !dirty && !busy
  useEffect(() => { if (cleanHistory) setCloseForHistory(true) }, [cleanHistory])
  const [file, setFile] = useState<File>()
  // The draft keeps a chosen artifact while its field is edited; it is not ready to continue until the field names it.
  const [sourceNamed, setSourceNamed] = useState(true)
  // The draft owns what the source field shows: every draft change the field did not make (a kind switch, discard,
  // apply saved draft) goes through `replaceDraft`, which remounts the field from the new draft, ready.
  const [generation, setGeneration] = useState(0)
  const focusSource = useRef(false)
  function replaceDraft(apply: () => void, focus = false) {
    focusSource.current = focus
    setFile(undefined)
    setSourceNamed(true)
    write.reset()
    setGeneration(at => at + 1)
    apply()
  }
  const step = draft.kind === 'upload' && !file ? 1 : draft.step
  const stage = useRef<HTMLHeadingElement>(null)
  const titleField = useRef<HTMLInputElement>(null)
  const lastStep = useRef(step)
  // The title step starts in its one field (Enter publishes with the default); back to the source starts at its heading.
  // Discard and apply saved draft remove their own button: the replaced draft starts at its source field.
  useEffect(() => {
    if (focusSource.current) (stage.current?.parentElement?.querySelector<HTMLElement>('.publication-picker :is(input, button), .publication-drop') ?? stage.current)?.focus()
    else if (step !== lastStep.current) (step === 2 ? titleField : stage).current?.focus()
    focusSource.current = false
    lastStep.current = step
  }, [step, generation])

  const label = replace ? 'replace page' : 'publish page'
  const sourceReady = draft.kind === 'upload' ? !!file : !!draft.source && sourceNamed
  const unknown = !busy && !!draft.awaitingResult
  const conflict = write.error instanceof ArtifactRefusal && write.error.status === 409
  // A refused bundle (invalid ZIP, no index.html, too large, source gone) is about the source: shown at the picker.
  const refusedSource = (error: unknown) => error instanceof ArtifactRefusal && [413, 422, ...(replace ? [] : [404])].includes(error.status)
  const sourceError = refusedSource(write.error)
  // The title the server gives a page when none is typed: page.json's title, else the <title> in index.html, else the
  // source name without its extension. A single HTML file has no page.json, so its own <title> is read here.
  const derivedTitle = draft.name.replace(/\.(html?|zip)$/i, '') || draft.name
  const html = step === 2 && draft.kind !== 'folder' && /\.html?$/i.test(draft.name)
  const ownTitle = useHtmlTitle(html ? file ?? (draft.kind === 'artifact' ? draft.source : undefined) : undefined)
  // A refused source disables submit; focus moves to the refusal. An unknown result: to the check the user must do next.
  const sourceErrorRef = useFocusWhen<HTMLParagraphElement>(sourceError)
  const checkRef = useFocusWhen<HTMLButtonElement>(write.error instanceof UnknownWrite)
  const missing = !!replace && !!query.data && !server
  const uncertainServer = conflict && !!replace && query.isError
  const refreshRef = useFocusWhen<HTMLButtonElement>(uncertainServer)
  // A refresh that ends the uncertainty removes its own button: focus moves to the notice that the page is gone, else
  // to the error row, which now names the current published page. Focus left behind by the press (the body, the
  // dialog, or the error row, which a WebKit click focuses) moves; focus on another control stays.
  const missingRef = useRef<HTMLParagraphElement>(null)
  const errorRowRef = useRef<HTMLDivElement>(null)
  const wasUncertain = useRef(false)
  useEffect(() => {
    const landing = (missing ? missingRef : errorRowRef).current
    const active = document.activeElement
    const leftBehind = active === document.body || active === landing?.closest('[role=dialog]') || !!errorRowRef.current?.contains(active)
    if (wasUncertain.current && !uncertainServer && leftBehind && landing) focusLanding(landing)
    wasUncertain.current = uncertainServer
  }, [uncertainServer, missing])
  const id = useId()
  // A page that is gone has its own notice; the conflict text would repeat it, unless a later refresh failed and needs its retry.
  const errorRow = ((write.error && !sourceError) || unknown) && !(missing && conflict && !uncertainServer)
  const keepDraftActions = dirty || phase === 'finishing'
  const blocked = !online || busy || stale || missing || unknown || uncertainServer

  function submit(event: FormEvent<HTMLFormElement>, complete: (afterClose?: () => void) => void) {
    event.preventDefault()
    if (blocked || !sourceReady || saving.current) return
    if (step === 1 && !replace) return edit({ step: 2 })
    // An explicit title is sent only when one was typed; otherwise the server derives it.
    const title = draft.title.trim() || undefined
    const source = draft.kind === 'upload' ? uploadSource(file!, replace ? undefined : title) : { kind: draft.kind, id: draft.source, title }
    saving.current = true
    holdFocusForWrite(event.currentTarget)
    edit({ awaitingResult: true })
    flush()
    write.mutate({ source, replace: server ?? replace }, {
      onSuccess: async page => {
        if (!page) { saving.current = false; return }
        clear()
        if (onSaved && !replace) setPhase('finishing')
        // Search failure cannot undo a successful publication.
        const outcome = await Promise.resolve(onSaved?.(page)).catch(() => undefined)
        setPhase('closing')
        complete(async () => {
          if (outcome) await outcome.open()
          else if (!onSaved) void navigate(pageLink(page.id))
          notice.success(`${replace ? 'page replaced. the published link is unchanged.' : 'page published.'}${outcome?.note ? ` ${outcome.note}` : ''}`)
        })
      },
      onError: error => {
        saving.current = false
        if (!(error instanceof UnknownWrite)) { edit({ awaitingResult: false, ...(refusedSource(error) && { step: 1 as const }) }); flush() }
      },
    })
  }

  return <>
    <Dialog open={!closeForHistory} title={label} onOpenChange={() => { if (navigation.state === 'blocked') navigation.cancel(); flush(); onClose() }} busy={busy} className={replace ? publicationDialog : `${publicationDialog} ${newPublicationDesktop}`}
      finalFocus={phase === 'closing' && !replace ? () => false : undefined}
      closeLabel={keepDraftActions ? 'close and keep draft' : 'cancel'} description={replace && <>replace the files for <strong>{replace.title}</strong>.</>}>
      {(cancel, complete) => <form onSubmit={event => submit(event, complete)}>
        {!online && <Note role="status" className="my-2">{pagesOffline}</Note>}
        {missing && <p ref={missingRef} id={`${id}-missing`} aria-labelledby={`${id}-missing`} tabIndex={-1} className="form-error m-0 text-(length:--text-2xs) text-danger empty:hidden focus-visible:outline-offset-(--focus-space)" role="alert">this page is no longer published. the replacement draft was not saved to the server.</p>}
        {stale ? <div>
          <p className="text-wrap">draft saved <Time iso={new Date(draft.savedAt).toISOString()} />. its server version differs from the current page.</p>
          <p>draft source: <strong>{draft.name}</strong>. current published page: <strong>{server?.title ?? replace?.title}</strong>.</p>
          <Button onClick={() => replaceDraft(() => edit({}), true)}>apply saved draft</Button>
        </div> : <fieldset disabled={busy} className="mt-[16px] mb-[12px] min-w-0 border-0 p-0 [&_h3]:m-0 [&_h3]:mb-[8px] [&_h3]:text-[length:1rem] [&>label]:grid [&>label]:gap-[4px]">
          <h3 ref={stage} tabIndex={-1}>{step === 1 ? 'choose the source' : 'name the page'}</h3>
          {step === 1 && <RadioGroup label="source kind" value={draft.kind} options={sourceKinds} onValueChange={value => {
            if (value === draft.kind) return
            const kind = value as typeof draft.kind
            replaceDraft(() => edit({ kind, source: kind === seed?.kind ? seed?.source.id ?? '' : '', name: kind === seed?.kind ? seed?.source.name ?? '' : '' }))
          }} />}
          {step === 1 && (draft.kind === 'upload' ? <PublicationFile file={file} previous={draft.name} disabled={busy} onFile={next => {
            setFile(next)
            write.reset()
            edit({ step: 1, name: next?.name ?? '' })
          }} /> : <PublicationSource key={generation} kind={draft.kind} source={draft.source ? { id: draft.source, name: draft.name } : undefined}
            onSource={(chosen, ready = true) => { write.reset(); setSourceNamed(ready); edit({ source: chosen?.id ?? '', name: chosen?.name ?? '' }) }} />)}
          {step === 1 && sourceError && <p ref={sourceErrorRef} tabIndex={-1} className="form-error m-0 text-(length:--text-2xs) text-danger empty:hidden" role="alert">{sentence(write.error?.message ?? '')} choose a different {draft.kind === 'folder' ? 'folder' : 'file'}.</p>}
          {step === 2 && <>
            <p className="publication-file border border-code-line bg-code-bg px-3 py-2 text-code-fg"><span className="text-muted">from </span><strong><code>{draft.name}</code></strong></p>
            <label><span>title <span className="text-muted">(optional)</span></span><Input ref={titleField}  name="title" autoComplete="off" enterKeyHint="go" value={draft.title}
              placeholder={html ? ownTitle ?? derivedTitle : 'the page’s own title'} aria-describedby="publication-title-hint" onChange={event => edit({ title: event.currentTarget.value })} /></label>
            {/* The hint names the default title in full; a long one is cut in the field. */}
            <p id="publication-title-hint" className={`${readingStyle} text-muted`}>{html ? <>leave empty to use <span className="wrap-anywhere">“{ownTitle ?? derivedTitle}”</span>.</>
              : <>leave empty to use the title in page.json or index.html, or <span className="wrap-anywhere">“{derivedTitle}”</span> if neither has one.</>}</p>
          </>}
        </fieldset>}
        {step === 1 && !stale && <PublishLimits replace={!!replace} />}
        {/* The write error sits in the dialog's error row, just above the buttons, so they do not move. */}
        {errorRow && <div ref={errorRowRef} tabIndex={-1} className="form-error m-0 text-(length:--text-2xs) text-danger empty:hidden" role="alert" aria-labelledby={`${id}-error ${id}-server`}>
          <p id={`${id}-error`}>{sentence(unknown ? 'status unknown. check published pages before retrying.' : missing && uncertainServer ? 'page list refresh failed.' : conflict ? `server conflict: ${write.error?.message}` : write.error?.message ?? '')} your draft is kept.</p>
          {uncertainServer ? <Button ref={refreshRef} busy={query.isFetching} onClick={() => void query.refetch()}>retry page refresh</Button> : (conflict || unknown) && <p id={`${id}-server`}>{server ? <>current published page: {server.title}, updated <Time iso={server.updated_at} />.</>
            : 'the publication list shows server content, not this draft.'}</p>}
          {unknown && <Button ref={checkRef}   onClick={() => { write.reset(); edit({ awaitingResult: false }) }}>i checked published pages</Button>}
        </div>}
        {phase === 'finishing' && <div id={`${id}-progress`} className="publication-status box-border min-h-(--error-row) py-(--error-gap) text-(length:--text-2xs) leading-[18px] text-muted" role="status">
          page published. checking search…
        </div>}
        <div className={`actions flex flex-wrap items-center gap-1.5 ${onSaved && !replace && step === 2 ? "pt-(--error-row)" : ""}`}>
          {cancel}
          {step === 2 && !stale && <Button className="ghost" disabled={busy} onClick={() => edit({ step: 1 })}>back</Button>}
          {keepDraftActions && !stale && <Button className="ghost" disabled={busy} onClick={() => replaceDraft(() => clear(true), true)}>discard draft</Button>}
          {/* A refused source stays refused: choose another before trying again. */}
          {!stale && <Button type="submit" className="primary" busy={busy} failed={write.isError} aria-describedby={phase === 'finishing' ? `${id}-progress` : undefined} data-advances={step === 1 && !replace ? '' : undefined}
            disabled={!busy && (!online || stale || missing || unknown || uncertainServer || !sourceReady || (step === 1 && sourceError))}>
            {busy ? replace ? 'replacing…' : phase === 'finishing' ? 'opening…' : 'publishing…' : step === 1 && !replace ? 'continue' : label}
          </Button>}
        </div>
      </form>}
    </Dialog>
    {phase !== 'closing' && navigation.state === 'blocked' && !cleanHistory && <Dialog open title={busy ? 'publication in progress' : 'leave this draft?'} initialFocus="cancel"
      closeLabel="keep editing" onOpenChange={navigation.cancel} finalFocus={navigation.finalFocus} description={busy ? 'wait for the current request to finish.' : 'keep the draft in this tab, or discard it before leaving.'}>
      {(cancel, complete) => <div className="actions flex flex-wrap items-center gap-1.5">{cancel}{!busy && <>
        <Button className="danger" onClick={() => complete(navigation.proceed(() => { clear(); onClose() }))}>discard and leave</Button>
        <Button className="primary" onClick={() => complete(navigation.proceed(() => { flush(); onClose() }))}>leave and keep draft</Button>
      </>}</div>}
    </Dialog>}
  </>
}

// The <title> of an HTML file (a chosen file, or an artifact by id) from its first 64 KiB, as the server reads it.
// undefined while it loads or when there is none.
function useHtmlTitle(source?: File | string) {
  const [title, setTitle] = useState<{ source: File | string; text?: string }>()
  useEffect(() => {
    if (!source) return
    const controller = new AbortController()
    const head = typeof source === 'string'
      ? fetch(`${api}/files/${encodeURIComponent(source)}/raw`, { headers: { Range: 'bytes=0-65535' }, signal: controller.signal }).then(response => response.ok ? response.text() : '')
      : source.slice(0, 65536).text()
    void head.then(text => setTitle({ source, text: new DOMParser().parseFromString(text, 'text/html').title || undefined }), () => {})
    return () => controller.abort()
  }, [source])
  return title && title.source === source ? title.text : undefined
}

function uploadSource(file: File, title?: string): PageSource {
  const body = new FormData()
  body.set('file', file)
  if (title) body.set('title', title)
  return body
}
