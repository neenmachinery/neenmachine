import { type FormEvent, useEffect, useId, useRef, useState } from 'react'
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
  return <a className="published-url" href={url} target="_blank" rel="noopener noreferrer">{url}</a>
}

export function CopyPageUrl({ url }: { url: string }) {
  return <CopyButton text={url} label="copy link" className="button" />
}

type Command = { action: 'upload' } | { action: 'publish'; kind: SourceKind; source: Crumb } |
  { action: 'replace' | 'delete'; page: PublishedPage }

export function PublishSource({ kind, source }: { kind: SourceKind; source: Crumb }) {
  const [open, setOpen] = useState(false)
  return <>
    <button type="button" className="button publish-trigger" aria-haspopup="dialog" onClick={(event) => {
      event.currentTarget.focus()
      setOpen(true)
    }}>{kind === 'folder' ? 'publish folder' : 'publish page'}</button>
    {open && <Publication command={{ action: 'publish', kind, source }} onClose={() => setOpen(false)} />}
  </>
}

export function Publication({ command, onClose, onSaved, onDeleted }: {
  command: Command; onClose: () => void; onSaved?: (page: PublishedPage) => void; onDeleted?: () => void
}) {
  const { action } = command
  const dialog = useRef<HTMLDialogElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const opener = useRef<HTMLElement>(null)
  const id = useId()
  const [mode, setMode] = useState<'upload' | SourceKind>('upload')
  const [source, setSource] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [published, setPublished] = useState<PublishedPage>()
  const cancel = useRef<HTMLButtonElement>(null)

  useEffect(() => {
    opener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null
    dialog.current!.showModal()
    if (action === 'delete') cancel.current?.focus()
  }, [action])
  useEffect(() => { if (published) heading.current?.focus() }, [published])

  const close = () => dialog.current?.close()
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy) return
    const form = new FormData(event.currentTarget)
    setBusy(true)
    setError('')
    try {
      if (command.action === 'delete') {
        await deletePage(command.page)
        close()
        onDeleted?.()
      } else {
        const title = String(form.get('title') ?? '').trim()
        if (!title) form.delete('title')
        const result = await publishPage(command.action === 'publish' ? { kind: command.kind, id: command.source.id, title } :
          mode === 'upload' ? form : { kind: mode, id: source }, command.action === 'replace' ? command.page : undefined)
        if (onSaved) {
          close()
          onSaved(result)
        } else setPublished(result)
      }
    } catch (error) {
      setError(failure(error))
    } finally {
      setBusy(false)
    }
  }

  const label = action === 'delete' ? 'delete page' : action === 'replace' ? 'replace page' :
    action === 'publish' && command.kind === 'folder' ? 'publish folder' : 'publish page'
  return <dialog ref={dialog} className="finder-command publication" aria-labelledby={id} onClose={(event) => {
      if (document.activeElement === document.body || event.currentTarget.contains(document.activeElement)) opener.current?.focus({ preventScroll: true })
      onClose()
    }}
    onCancel={(event) => { if (busy) event.preventDefault() }}>
    <h2 id={id} ref={heading} tabIndex={-1}>{published ? 'page published' : label}</h2>
    {published ? <>
      <PageUrl url={published.url} />
      <div className="actions">
        <CopyPageUrl url={published.url} />
        <Link className="button" to={pageLink(published.id)} onClick={close}>manage page</Link>
        <button type="button" className="button ghost" onClick={close}>done</button>
      </div>
    </> : <form onSubmit={submit}>
      {action === 'delete' ? <p>delete <strong>{command.page.title}</strong>? its published link will stop working. this cannot be undone.</p> : <>
        {command.action === 'publish' && <p>from <strong>{command.source.name}</strong></p>}
        {action === 'replace' && <>
          <p>replace all files in <strong>{command.page.title}</strong>. its published link stays the same.</p>
          <label>source<select aria-label="source" className="input" value={mode} disabled={busy} onChange={(event) => {
            setMode(event.target.value as typeof mode)
            setSource('')
            setError('')
          }}>
            <option value="upload">upload file</option><option value="artifact">artifact</option><option value="folder">folder</option>
          </select></label>
        </>}
        {(action === 'upload' || action === 'publish') && <label>{action === 'upload' ? 'title (optional)' : 'title'}
          <input className="input" name="title" defaultValue={command.action === 'publish' ? command.source.name : ''} required={action === 'publish'} disabled={busy} />
        </label>}
        {action !== 'publish' && (mode === 'upload'
          ? <label>HTML or ZIP file<input className="input" type="file" name="file" accept=".html,.htm,.zip" required disabled={busy} /></label>
          : <SourcePicker key={mode} kind={mode} value={source} onChange={setSource} disabled={busy} />)}
        <PublishLimits />
      </>}
      {error && <p className="form-error" role="alert">{error}</p>}
      <div className="actions">
        <button ref={cancel} type="button" className="button ghost" disabled={busy} onClick={close}>cancel</button>
        <button type="submit" className={`button ${action === 'delete' ? 'danger' : 'primary'}`}
          disabled={busy || (action === 'replace' && mode !== 'upload' && !source)}>
          {busy ? (action === 'delete' ? 'deleting…' : 'publishing…') : label}
        </button>
      </div>
    </form>}
  </dialog>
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
