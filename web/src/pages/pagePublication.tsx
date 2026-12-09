import { type FormEvent, useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router'
import { UnknownWrite } from '../api'
import { Dialog } from '../Dialog'
import { holdFocusForWrite } from '../formWrite'
import { Time } from '../Time'
import { notice } from '../notice'
import { Button, focusLanding, RadioGroup } from '../ui'
import { ArtifactRefusal } from './artifactCommands'
import { api, type Crumb } from './artifactsApi'
import { pageLink, type PageSource, type PublishedPage, type SourceKind } from './pagesApi'
import { pagesOffline, usePages, usePageWrite } from './pagesQuery'
import { usePublicationDraft } from './publicationDraft'
import { PublicationFile, PublicationSource } from './publicationSource'

export { canPublish } from './publicationSource'

type Command = { action: 'publish'; kind?: never } | { action: 'publish'; kind: SourceKind; source: Crumb } |
  { action: 'replace'; page: PublishedPage }

const sourceKinds = [{ value: 'upload', label: 'upload file' }, { value: 'artifact', label: 'artifact' }, { value: 'folder', label: 'folder' }]

function PublishLimits() {
  return <details className="publish-limits">
    <summary>publishing limits</summary>
    <p>use a standalone HTML file, or a ZIP or folder with <code>index.html</code> at its root. use relative asset paths.</p>
    <p>no authored <code>&lt;base&gt;</code>, direct workers (including module workers), forms, popups, persistent storage, or server router fallback.</p>
    <p>external loads are limited to scripts and styles from cdn.jsdelivr.net, unpkg.com, cdnjs.cloudflare.com, and esm.sh.</p>
  </details>
}

// A write result that disables the focused submit moves focus to the element this ref marks, not to the page body.
function useFocusWhen<T extends HTMLElement>(when: boolean) {
  const ref = useRef<T>(null)
  useEffect(() => { if (when && ref.current) focusLanding(ref.current) }, [when])
  return ref
}

// Server messages may lack a final period ("invalid ZIP archive"); the draft note follows as its own sentence.
const sentence = (text: string) => /[.!?]$/.test(text) ? text : `${text}.`

export function RevokePublication({ page, onClose, onRevoked }: {
  page: PublishedPage; onClose: () => void; onRevoked: () => void
}) {
  const { online } = usePages(false)
  const write = usePageWrite()
  // An unknown result disables revoke; focus moves to what happened (then cancel), not to the page body.
  const errorRef = useFocusWhen<HTMLParagraphElement>(write.error instanceof UnknownWrite)
  return <Dialog open title={`revoke ${page.title}?`} intent="danger" busy={write.isPending} className="publication" onOpenChange={onClose}
    description="the published link will stop working, and the page's earlier versions are deleted. revocation is irreversible.">
    {(cancel, complete) => <form onSubmit={event => {
      event.preventDefault()
      write.mutate({ revoke: page }, { onSuccess: () => complete(onRevoked) })
    }}>
      {!online && <p role="status">{pagesOffline}</p>}
      {write.error && <p ref={errorRef} tabIndex={-1} className="form-error" role="alert">{write.error.message}</p>}
      <div className="actions">{cancel}<Button type="submit" className="danger" busy={write.isPending}
        disabled={!online || write.error instanceof UnknownWrite}>{write.isPending ? 'revoking…' : 'revoke page'}</Button></div>
    </form>}
  </Dialog>
}

export function Publication({ command, onClose, onSaved }: {
  command: Command; onClose: () => void; onSaved?: (page: PublishedPage) => string | void
}) {
  const navigate = useNavigate()
  const replace = command.action === 'replace' ? command.page : undefined
  const seed = command.action === 'publish' && command.kind ? command : undefined
  const { query, online } = usePages(!!replace)
  const server = replace && query.data?.find(page => page.id === replace.id)
  const write = usePageWrite()
  const { draft, dirty, stale, blocker, edit, flush, clear } = usePublicationDraft(
    replace ? `replace:${replace.id}` : seed ? `${seed.kind}:${seed.source.id}` : 'new',
    replace ? server?.updated_at ?? replace.updated_at : 'new',
    { kind: seed?.kind ?? 'upload', source: seed?.source.id ?? '', name: seed?.source.name ?? '', title: '', step: 1 }, write.isPending)
  const [closeForHistory, setCloseForHistory] = useState(false)
  const cleanHistory = blocker.state === 'blocked' && !dirty && !write.isPending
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
  const leaving = useRef(false)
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
  const unknown = !write.isPending && !!draft.awaitingResult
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
  const blocked = !online || write.isPending || stale || missing || unknown || uncertainServer

  function submit(event: FormEvent<HTMLFormElement>, saved: (page: PublishedPage) => void) {
    event.preventDefault()
    if (blocked || !sourceReady) return
    if (step === 1 && !replace) return edit({ step: 2 })
    // An explicit title is sent only when one was typed; otherwise the server derives it.
    const title = draft.title.trim() || undefined
    const source = draft.kind === 'upload' ? uploadSource(file!, replace ? undefined : title) : { kind: draft.kind, id: draft.source, title }
    holdFocusForWrite(event.currentTarget)
    edit({ awaitingResult: true })
    flush()
    write.mutate({ source, replace: server ?? replace }, {
      onSuccess: page => {
        if (!page) return
        clear()
        saved(page)
      },
      onError: error => {
        if (!(error instanceof UnknownWrite)) { edit({ awaitingResult: false, ...(refusedSource(error) && { step: 1 as const }) }); flush() }
      },
    })
  }

  return <>
    <Dialog open={!closeForHistory} title={label} onOpenChange={() => { if (cleanHistory) blocker.reset(); flush(); onClose() }} busy={write.isPending} className="publication"
      closeLabel={dirty ? 'close and keep draft' : 'cancel'} description={replace && <>replace the files for <strong>{replace.title}</strong>. the published link stays the same.
        a page.json title in the new files renames the page. the current version stays in history, which keeps the newest 20 versions.</>}>
      {(cancel, complete) => <form onSubmit={event => submit(event, page => complete(() => {
        // The owner may add one sentence to the notice, for example why the library changed.
        const note = onSaved ? onSaved(page) : void navigate(pageLink(page.id))
        notice.success(`${replace ? 'page replaced. the published link is unchanged.' : 'page published.'}${note ? ` ${note}` : ''}`)
      }))}>
        {!online && <p role="status">{pagesOffline}</p>}
        {missing && <p role="alert">this page is no longer published. the replacement draft was not saved to the server.</p>}
        {((write.error && !sourceError) || unknown) && <div className="form-error" role="alert">
          <p>{sentence(unknown ? 'status unknown. check published pages before retrying.' : conflict ? `server conflict: ${write.error?.message}` : write.error?.message ?? '')} your draft is kept.</p>
          {uncertainServer ? <button ref={refreshRef} type="button" className="button" onClick={() => void query.refetch()}>retry page refresh</button> : (conflict || unknown) && <p>{server ? <>current published page: {server.title}, updated <Time iso={server.updated_at} />.</>
            : 'the publication list shows server content, not this draft.'}</p>}
          {unknown && <button ref={checkRef} type="button" className="button" onClick={() => { write.reset(); edit({ awaitingResult: false }) }}>i checked published pages</button>}
        </div>}
        {stale ? <div className="publication-review">
          <p>draft saved <Time iso={new Date(draft.savedAt).toISOString()} />. its server version differs from the current page.</p>
          <p>draft source: <strong>{draft.name}</strong>. current published page: <strong>{server?.title ?? replace?.title}</strong>.</p>
          <button type="button" className="button" onClick={() => replaceDraft(() => edit({}), true)}>apply saved draft</button>
        </div> : <fieldset disabled={write.isPending} className="publication-stage">
          <h3 ref={stage} tabIndex={-1}>{step === 1 ? 'choose the source' : 'name the page'}</h3>
          {step === 1 && <RadioGroup label="source kind" value={draft.kind} options={sourceKinds} onValueChange={value => {
            if (value === draft.kind) return
            const kind = value as typeof draft.kind
            replaceDraft(() => edit({ kind, source: kind === seed?.kind ? seed?.source.id ?? '' : '', name: kind === seed?.kind ? seed?.source.name ?? '' : '' }))
          }} />}
          {step === 1 && (draft.kind === 'upload' ? <PublicationFile file={file} previous={draft.name} disabled={write.isPending} onFile={next => {
            setFile(next)
            write.reset()
            edit({ step: 1, name: next?.name ?? '' })
          }} /> : <PublicationSource key={generation} kind={draft.kind} source={draft.source ? { id: draft.source, name: draft.name } : undefined}
            onSource={(chosen, ready = true) => { write.reset(); setSourceNamed(ready); edit({ source: chosen?.id ?? '', name: chosen?.name ?? '' }) }} />)}
          {step === 1 && sourceError && <p ref={sourceErrorRef} tabIndex={-1} className="form-error" role="alert">{sentence(write.error?.message ?? '')} choose a different {draft.kind === 'folder' ? 'folder' : 'file'}.</p>}
          {step === 2 && <>
            <p className="publication-file"><span className="muted">from</span><strong>{draft.name}</strong></p>
            <label><span>title <span className="muted">(optional)</span></span><input ref={titleField} className="input" name="title" autoComplete="off" enterKeyHint="go" value={draft.title}
              placeholder={html ? ownTitle ?? derivedTitle : 'the page’s own title'} aria-describedby="publication-title-hint" onChange={event => edit({ title: event.currentTarget.value })} /></label>
            {/* The hint names the default title in full; a long one is cut in the field. */}
            <p id="publication-title-hint" className="muted">{html ? <>leave empty to use <span className="publication-default-title">“{ownTitle ?? derivedTitle}”</span>.</>
              : <>leave empty to use the title in page.json or index.html, or <span className="publication-default-title">“{derivedTitle}”</span> if neither has one.</>}</p>
          </>}
        </fieldset>}
        {step === 1 && !stale && <PublishLimits />}
        <div className="actions">
          {cancel}
          {step === 2 && !stale && <button type="button" className="button ghost" disabled={write.isPending} onClick={() => edit({ step: 1 })}>back</button>}
          {dirty && !stale && <button type="button" className="button ghost" disabled={write.isPending} onClick={() => replaceDraft(() => clear(true), true)}>discard draft</button>}
          {/* A refused source stays refused: choose another before trying again. */}
          {!stale && <Button ref={actsOnOnePress} type="submit" className="primary" busy={write.isPending}
            disabled={!online || stale || missing || unknown || uncertainServer || !sourceReady || (step === 1 && sourceError)}>
            {write.isPending ? replace ? 'replacing…' : 'publishing…' : step === 1 && !replace ? 'continue' : label}
          </Button>}
        </div>
      </form>}
    </Dialog>
    {blocker.state === 'blocked' && !cleanHistory && <Dialog open title={write.isPending ? 'publication in progress' : 'leave this draft?'} initialFocus="cancel"
      closeLabel="keep editing" onOpenChange={() => { if (!leaving.current) blocker.reset?.() }} description={write.isPending ? 'wait for the current request to finish.' : 'keep the draft in this tab, or discard it before leaving.'}>
      {(cancel, complete) => <div className="actions">{cancel}{!write.isPending && <>
        <button type="button" className="button danger" onClick={() => { leaving.current = true; complete(() => { clear(); onClose(); blocker.proceed?.() }) }}>discard and leave</button>
        <button type="button" className="button primary" onClick={() => { leaving.current = true; complete(() => { flush(); onClose(); blocker.proceed?.() }) }}>leave and keep draft</button>
      </>}</div>}
    </Dialog>}
  </>
}

// One press rule for the submit button: a pointer press acts only if it began on this button while enabled, and is not
// the second press of a double press. A press on the disabled button does nothing at all: it keeps focus in the source
// field and its list open, so nothing names the pick again and enables the button mid-press. The button is continue,
// then publish page in the same place, so the second tap of a quick double tap on continue would publish at once.
// The window capture listener runs before the list's outside-press handler; a keyboard click (detail 0) has no press.
const doublePress = 300
function actsOnOnePress(button: HTMLButtonElement | null) {
  if (!button) return
  let pressed = false
  let acted = -Infinity
  const down = (event: PointerEvent) => {
    // A double press is two presses in a row on this button.
    if (!(event.target instanceof Node && button.contains(event.target))) return void (acted = -Infinity)
    if (button.disabled) {
      event.preventDefault()
      event.stopPropagation()
    }
    pressed = !button.disabled && event.timeStamp - acted >= doublePress
  }
  const click = (event: MouseEvent) => {
    if (!event.detail) return
    if (pressed) acted = event.timeStamp
    else event.preventDefault()
    pressed = false
  }
  window.addEventListener('pointerdown', down, true)
  button.addEventListener('click', click)
  return () => {
    window.removeEventListener('pointerdown', down, true)
    button.removeEventListener('click', click)
  }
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
