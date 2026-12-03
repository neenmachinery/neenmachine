import { type FormEvent, type ReactNode, type RefObject, useEffect, useId, useRef, useState } from 'react'
import { Link } from 'react-router'
import { Glyph } from '../ui'
import { CopyButton, failure } from './artifactCommands'
import { type Artifact, type Crumb, type Listing, list, pageSize } from './artifactsApi'
import { deletePage, pageLink, publishPage, type PublishedPage, type SourceKind } from './pagesApi'

export const canPublish = (artifact: Artifact) => /\.(html?|zip)$/i.test(artifact.name)

function PublishLimits() {
  return <details className="publish-limits">
    <summary>publishing limits</summary>
    <p>use a standalone HTML file, or a ZIP or folder with <code>index.html</code> at its root. use relative asset paths.</p>
    <p>no authored <code>&lt;base&gt;</code>, direct workers (including module workers), forms, popups, persistent storage, or server router fallback.</p>
    <p>external loads are limited to scripts and styles from cdn.jsdelivr.net, unpkg.com, cdnjs.cloudflare.com, and esm.sh.</p>
  </details>
}

export function PageUrl({ url }: { url: string }) {
  return <a className="published-url" href={url} title={url} target="_blank" rel="noopener noreferrer">{url}</a>
}

export function CopyPageUrl({ url }: { url: string }) {
  return <CopyButton text={url} label="copy link" className="button" />
}

type Command = { action: 'upload' } | { action: 'publish'; kind: SourceKind; source: Crumb } |
  { action: 'replace'; page: PublishedPage }

function publicationLabel(command: Command) {
  if (command.action === 'replace') return 'replace page'
  if (command.action === 'publish' && command.kind === 'folder') return 'publish folder'
  return 'publish page'
}

export function PublishSource({ kind, source }: { kind: SourceKind; source: Crumb }) {
  const [open, setOpen] = useState(false)
  const command = { action: 'publish' as const, kind, source }
  return <>
    <button type="button" className="button publish-trigger" aria-haspopup="dialog" onClick={(event) => {
      event.currentTarget.focus()
      setOpen(true)
    }}>{publicationLabel(command)}</button>
    {open && <Publication command={command} onClose={() => setOpen(false)} />}
  </>
}

function PublicationDialog({ dialog, title, busy, onClose, children }: {
  dialog: RefObject<HTMLDialogElement | null>; title: string; busy: boolean; onClose: () => void; children: ReactNode
}) {
  const id = useId()
  const opener = useRef<HTMLElement>(null)
  useEffect(() => {
    opener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null
    dialog.current!.showModal()
  }, [dialog])

  return <dialog ref={dialog} className="finder-command publication" aria-labelledby={id} onClose={(event) => {
    if (document.activeElement === document.body || event.currentTarget.contains(document.activeElement)) opener.current?.focus({ preventScroll: true })
    onClose()
  }} onCancel={(event) => { if (busy) event.preventDefault() }}>
    <h2 id={id} tabIndex={-1}>{title}</h2>
    {children}
  </dialog>
}

export function DeletePublication({ page, onClose, onDeleted }: {
  page: PublishedPage; onClose: () => void; onDeleted: () => void
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const cancel = useRef<HTMLButtonElement>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => { cancel.current?.focus() }, [])

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy) return
    setBusy(true)
    setError('')
    try {
      await deletePage(page)
      dialog.current?.close()
      onDeleted()
    } catch (error) {
      setError(failure(error))
    } finally {
      setBusy(false)
    }
  }

  return <PublicationDialog dialog={dialog} title="delete page" busy={busy} onClose={onClose}>
    <form onSubmit={submit}>
      <p>delete <strong>{page.title}</strong>? its published link will stop working. this cannot be undone.</p>
      {error && <p className="form-error" role="alert">{error}</p>}
      <div className="actions">
        <button ref={cancel} type="button" className="button ghost" disabled={busy} onClick={() => dialog.current?.close()}>cancel</button>
        <button type="submit" className="button danger" disabled={busy}>{busy ? 'deleting…' : 'delete page'}</button>
      </div>
    </form>
  </PublicationDialog>
}

function savePublication(command: Command, form: FormData, kind: 'upload' | SourceKind, source: string) {
  if (command.action === 'replace') return publishPage(kind === 'upload' ? form : { kind, id: source }, command.page)
  const title = String(form.get('title') ?? '').trim()
  if (command.action === 'publish') return publishPage({ kind: command.kind, id: command.source.id, title })
  if (!title) form.delete('title')
  return publishPage(form)
}

function PublishTitle({ command, busy }: { command: Exclude<Command, { action: 'replace' }>; busy: boolean }) {
  const source = command.action === 'publish' ? command.source : undefined
  return <label>{source ? 'title' : 'title (optional)'}
    <input className="input" name="title" defaultValue={source?.name ?? ''} required={!!source} disabled={busy} />
  </label>
}

export function Publication({ command, onClose, onSaved }: {
  command: Command; onClose: () => void; onSaved?: (page: PublishedPage) => void
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [kind, setKind] = useState<'upload' | SourceKind>('upload')
  const [source, setSource] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [published, setPublished] = useState<PublishedPage>()
  const errorMessage = useRef<HTMLParagraphElement>(null)

  useEffect(() => { if (published) dialog.current?.querySelector('h2')?.focus() }, [published])
  useEffect(() => { if (error) errorMessage.current?.focus() }, [error])

  const close = () => dialog.current?.close()
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy) return
    const form = new FormData(event.currentTarget)
    setBusy(true)
    setError('')
    try {
      const result = await savePublication(command, form, kind, source)
      if (!onSaved) return setPublished(result)
      close()
      onSaved(result)
    } catch (error) {
      setError(failure(error))
    } finally {
      setBusy(false)
    }
  }

  const label = publicationLabel(command)
  if (published) return <PublicationDialog dialog={dialog} title="page published" busy={busy} onClose={onClose}>
    <PageUrl url={published.url} />
    <div className="actions">
      <CopyPageUrl url={published.url} />
      <Link className="button" to={pageLink(published.id)} onClick={close}>manage page</Link>
      <button type="button" className="button ghost" onClick={close}>done</button>
    </div>
  </PublicationDialog>

  return <PublicationDialog dialog={dialog} title={label} busy={busy} onClose={onClose}>
    <form onSubmit={submit}>
      {command.action === 'publish' && <p>from <strong>{command.source.name}</strong></p>}
      {command.action === 'replace' ? <>
        <p>replace all files in <strong>{command.page.title}</strong>. its published link stays the same.</p>
        <label>source<select aria-label="source" className="input" value={kind} disabled={busy} onChange={(event) => {
          setKind(event.target.value as typeof kind)
          setSource('')
          setError('')
        }}>
          <option value="upload">upload file</option><option value="artifact">artifact</option><option value="folder">folder</option>
        </select></label>
      </> : <PublishTitle command={command} busy={busy} />}
      {command.action !== 'publish' && (kind === 'upload'
        ? <label>HTML or ZIP file<input className="input" type="file" name="file" accept=".html,.htm,.zip" required disabled={busy} /></label>
        : <SourcePicker key={kind} kind={kind} value={source} onChange={setSource} disabled={busy} />)}
      <PublishLimits />
      {error && <p ref={errorMessage} className="form-error" role="alert" tabIndex={-1}>{error}</p>}
      <div className="actions">
        <button type="button" className="button ghost" disabled={busy} onClick={close}>cancel</button>
        <button type="submit" className="button primary" disabled={busy || (kind !== 'upload' && !source)}>
          {busy ? 'publishing…' : label}
        </button>
      </div>
    </form>
  </PublicationDialog>
}

function SourcePicker({ kind, value, onChange, disabled }: { kind: SourceKind; value: string; onChange: (id: string) => void; disabled: boolean }) {
  const [folder, setFolder] = useState('')
  const [offset, setOffset] = useState(0)
  const [listing, setListing] = useState<Listing>()
  const [error, setError] = useState('')
  const [retry, setRetry] = useState(0)
  const location = useRef<HTMLParagraphElement>(null)

  useEffect(() => {
    const controller = new AbortController()
    list(folder, '', false, offset, kind === 'folder' ? 1 : pageSize, controller.signal).then((result) => {
      if (controller.signal.aborted) return
      if (result) setListing(result)
      else setError('this folder no longer exists.')
    }, (error) => { if (!controller.signal.aborted) setError(failure(error)) })
    return () => controller.abort()
  }, [folder, kind, offset, retry])

  function browse(next: string, at = 0) {
    location.current?.focus()
    onChange('')
    setListing(undefined)
    setError('')
    setFolder(next)
    setOffset(at)
  }

  const path = listing?.path ?? []
  const parent = path.at(-2)?.id ?? ''
  const artifacts = listing?.items.filter(canPublish) ?? []
  return <div className="publication-picker">
    <p className="picker-head" tabIndex={-1} ref={location}><Glyph name="folder" />{['artifacts', ...path.map(({ name }) => name)].join(' / ')}</p>
    {!listing ? <>
      {error ? <><p role="alert" className="form-error">{error}</p><button type="button" className="button" onClick={() => { setError(''); setRetry(retry + 1) }}>retry sources</button></>
        : <p role="status" className="muted">loading sources…</p>}
      {folder && <button type="button" className="button" onClick={() => browse('')}>back to artifacts</button>}
    </> : <>
      <div className="actions">
        {folder && <button type="button" className="button" disabled={disabled} onClick={() => browse(parent)}>up one folder</button>}
        {kind === 'folder' && folder && <button type="button" className="button toggle" aria-pressed={value === folder}
          disabled={disabled} onClick={() => onChange(folder)}>use this folder</button>}
      </div>
      {!!listing.folders.length && <label>browse folders<select aria-label="browse folders" className="input" value="" disabled={disabled} onChange={(event) => browse(event.target.value)}>
        <option value="" disabled>open a folder…</option>
        {listing.folders.map(({ id, name }) => <option key={id} value={id}>{name}</option>)}
      </select></label>}
      {kind === 'artifact' && <>
        {artifacts.length ? <label>artifact<select aria-label="artifact" className="input" value={value} disabled={disabled} onChange={(event) => onChange(event.target.value)}>
          <option value="" disabled>choose a file…</option>
          {artifacts.map(({ id, name }) => <option key={id} value={id}>{name}</option>)}
        </select></label> : <p className="muted">no HTML or ZIP files in this batch.</p>}
        <div className="actions">
          {offset > 0 && <button type="button" className="button" disabled={disabled} onClick={() => browse(folder, offset - pageSize)}>previous files</button>}
          {offset + listing.items.length < listing.total && <button type="button" className="button" disabled={disabled} onClick={() => browse(folder, offset + pageSize)}>next files</button>}
        </div>
      </>}
      {kind === 'folder' && !folder && !listing.folders.length && <p className="muted">no folders yet.</p>}
    </>}
  </div>
}
