import { type ReactNode, useEffect, useId, useRef, useState } from 'react'
import { Link, type LoaderFunctionArgs, useLoaderData, useNavigate, useRevalidator } from 'react-router'
import { readJson } from '../api'
import { PageHeader } from '../AppShell'
import { parseCsv } from '../csv'
import { Time } from '../Time'
import { type Artifact, type Crumb, type Listing, Crumbs, Curl, errorText, failure, folderUrl, isArtifact, list, mutate, shellQuote, size } from './artifacts'

const textCap = 1_000_000
const rowCap = 200

export async function loader({ params, request }: LoaderFunctionArgs): Promise<{ artifact: Artifact; path: Crumb[] } | null> {
  const response = await fetch(`/artifacts/api/files/${encodeURIComponent(params.id!)}`, { signal: request.signal, cache: 'no-store' })
  if (response.status === 404) return null
  const artifact = await readJson<Artifact>(response, isArtifact)
  // The folder's listing names the folders above the file, for the breadcrumb.
  const folder = artifact.folder_id ? await list(artifact.folder_id, '', false, 0, 1, request.signal) : null
  return { artifact, path: folder?.path ?? [] }
}

export function Component() {
  const data = useLoaderData<typeof loader>()
  const navigate = useNavigate()
  const { revalidate } = useRevalidator()

  // Uploads happen on the list page; here a dropped file must not make the browser leave the app.
  useEffect(() => {
    const block = (event: DragEvent) => {
      if (event.dataTransfer?.types.includes('Files')) event.preventDefault()
    }
    window.addEventListener('dragover', block)
    window.addEventListener('drop', block)
    return () => {
      window.removeEventListener('dragover', block)
      window.removeEventListener('drop', block)
    }
  }, [])

  if (!data) {
    return (
      <main className="artifacts">
        <title>not found · neenmachine</title>
        <PageHeader title={<Crumbs path={[]} current="not found" />} />
        <p className="list-note">file not found. it was deleted, or the link is wrong. <Link to="/artifacts">all files</Link></p>
      </main>
    )
  }

  const { artifact, path } = data
  return (
    <main className="artifacts">
      <title>{`${artifact.name} · neenmachine`}</title>
      <PageHeader title={<Crumbs path={path} current={artifact.name} />} />
      <article className="artifact-page">
        <p className="event-kind"><Glyph name={artifact.kind} />{artifact.kind}</p>
        <h2 className="artifact-name">{artifact.name}</h2>
        <ArtifactView key={artifact.id} artifact={artifact} onMoved={() => void revalidate()}
          onDeleted={() => navigate(folderUrl(artifact.folder_id), { replace: true, viewTransition: true })} />
      </article>
    </main>
  )
}

// Small 16px line icons for this page: file kinds, folders and the header actions.
const glyphs: Record<string, string> = {
  folder: 'M1.75 4.25v8.5h12.5v-7H8l-1.5-1.5Z',
  'folder-plus': 'M1.75 4.25v8.5h12.5v-7H8l-1.5-1.5ZM8 7.5v3.5M6.25 9.25h3.5',
  file: 'M4 1.75h5l3 3v9.5H4ZM9 1.75v3h3',
  text: 'M4 1.75h5l3 3v9.5H4ZM9 1.75v3h3M6 8.5h4M6 11h4',
  image: 'M2.25 2.75h11.5v10.5H2.25ZM2.25 11l3.5-3.5 3 3 2-2 3 3M10.5 5.75h.01',
  audio: 'M3 6.5v3M5.5 4.5v7M8 2.5v11M10.5 5v6M13 7v2',
  video: 'M1.75 3.75h9v8.5h-9ZM10.75 7l3.5-2v6l-3.5-2',
  table: 'M2.25 2.75h11.5v10.5H2.25ZM2.25 6.25h11.5M2.25 9.75h11.5M6.5 6.25v7',
  code: 'M5.5 4.5 2 8l3.5 3.5M10.5 4.5 14 8l-3.5 3.5',
  chevron: 'M6 3.5 10.5 8 6 12.5',
  up: 'M8 13V3M4 7l4-4 4 4',
  upload: 'M8 10.5V2.5M4.5 6 8 2.5 11.5 6M2.5 10.5v3h11v-3',
  terminal: 'M2.25 2.75h11.5v10.5H2.25ZM4.75 6l2 2-2 2M8.5 10.5h3',
  more: 'M3.5 8h.01M8 8h.01M12.5 8h.01',
  move: 'M1.75 4.25v8.5h12.5v-7H8l-1.5-1.5ZM6 9.25h4M8.5 7.5l1.75 1.75L8.5 11',
}
const kindGlyph: Record<string, string> = { image: 'image', audio: 'audio', video: 'video', pdf: 'text', text: 'text', markdown: 'text', json: 'code', csv: 'table' }

export function Glyph({ name }: { name: string }) {
  const d = glyphs[name] ?? glyphs[kindGlyph[name] ?? 'file']
  return (
    <svg className={`glyph file-glyph ${name === 'folder' ? 'folder' : ''}`} viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">
      <path d={d} fill="none" stroke="currentColor" strokeWidth={name === 'more' ? 2.25 : 1.5} strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  )
}

// A button that opens a small popover under it. Escape or a click outside closes it; focus moves in on open
// and back to the button when escape closes it. `children` get a close function.
export function Menu({ label, icon, text, children }: { label: string; icon: string; text?: string; children: (close: () => void) => ReactNode }) {
  const [open, setOpen] = useState(false)
  const anchor = useRef<HTMLSpanElement>(null)
  const button = useRef<HTMLButtonElement>(null)
  const pop = useRef<HTMLDivElement>(null)
  const id = useId()

  useEffect(() => {
    if (!open) return
    pop.current?.querySelector<HTMLElement>('input, button, a, pre')?.focus()
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented) return
      event.preventDefault()
      setOpen(false)
      button.current?.focus()
    }
    const onPointerDown = (event: PointerEvent) => {
      if (!anchor.current?.contains(event.target as Node)) setOpen(false)
    }
    // Capture: escape closes the menu before the panel around it sees the key and closes too.
    window.addEventListener('keydown', onKeyDown, true)
    window.addEventListener('pointerdown', onPointerDown)
    return () => {
      window.removeEventListener('keydown', onKeyDown, true)
      window.removeEventListener('pointerdown', onPointerDown)
    }
  }, [open])

  return (
    <span ref={anchor} className="menu-anchor">
      <button ref={button} type="button" className={text ? 'button' : 'icon-button'} aria-label={text ? undefined : label} title={label}
        aria-expanded={open} aria-controls={open ? id : undefined} onClick={() => setOpen(!open)}>
        <Glyph name={icon} />{text && <span className="label">{text}</span>}
      </button>
      {open && <div ref={pop} id={id} className="menu" role="dialog" aria-label={label}>{children(() => setOpen(false))}</div>}
    </span>
  )
}

// Move a file: browse the folders from the top, then move it into the folder shown.
function MoveTo({ artifact, onMoved }: { artifact: Artifact; onMoved: (artifact: Artifact, to: string) => void }) {
  return (
    <Menu label="move to folder" icon="move" text="move to">
      {(close) => <FolderPicker artifact={artifact} onMoved={(moved, to) => { close(); onMoved(moved, to) }} />}
    </Menu>
  )
}

function FolderPicker({ artifact, onMoved }: { artifact: Artifact; onMoved: (artifact: Artifact, to: string) => void }) {
  const [at, setAt] = useState('')
  const [listing, setListing] = useState<Listing | { error: string } | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    setListing(null)
    list(at, '', false, 0, 1, controller.signal)
      .then((found) => setListing(found ?? { error: 'this folder was deleted.' }))
      .catch((error) => controller.signal.aborted || setListing({ error: failure(error) }))
    return () => controller.abort()
  }, [at])

  const path = listing && !('error' in listing) ? listing.path : []
  const name = path.at(-1)?.name ?? 'top folder'
  const here = (artifact.folder_id ?? '') === at
  async function move() {
    setBusy(true)
    setError('')
    try {
      onMoved(await mutate('PATCH', `/files/${encodeURIComponent(artifact.id)}`, { folder_id: at || null }), name)
    } catch (error) {
      setError(failure(error))
      setBusy(false)
    }
  }

  return (
    <div className="picker">
      <p className="picker-head">
        {at ? <button type="button" className="icon-button" aria-label="up one folder" title="up one folder"
          onClick={() => setAt(path.at(-2)?.id ?? '')}><Glyph name="up" /></button> : <Glyph name="folder" />}
        <span className="row-title">{at ? path.map(({ name }) => name).join(' / ') || '…' : 'top folder'}</span>
      </p>
      {!listing ? <p className="muted picker-note" role="status">loading…</p>
        : 'error' in listing ? <p className="form-error" role="alert">{listing.error}</p>
        : listing.folders.length === 0 ? <p className="muted picker-note">no folders inside.</p>
        : <ul className="picker-list">{listing.folders.map((folder) => <li key={folder.id}>
          <button type="button" onClick={() => setAt(folder.id)}><Glyph name="folder" /><span className="row-title">{folder.name}</span><Glyph name="chevron" /></button>
        </li>)}</ul>}
      <p className="form-error" role="alert">{error}</p>
      <button type="button" className="button primary" disabled={here || busy || !listing || 'error' in listing} onClick={() => void move()}>
        {here ? 'the file is here' : busy ? 'moving…' : `move to ${name}`}
      </button>
    </div>
  )
}

// Facts, download and delete, curl help and the preview of one file: the full page and the list's panel.
// `children` are extra actions placed after download.
export function ArtifactView({ artifact, onDeleted, onMoved, children }: { artifact: Artifact; onDeleted: () => void; onMoved: (artifact: Artifact, to: string) => void; children?: ReactNode }) {
  const [confirming, setConfirming] = useState(false)
  const [deleting, setDeleting] = useState(false)
  const [error, setError] = useState('')
  const deleteButton = useRef<HTMLButtonElement>(null)
  const cancelButton = useRef<HTMLButtonElement>(null)
  const restoreFocus = useRef(false)

  useEffect(() => {
    if (confirming) {
      cancelButton.current?.focus()
      restoreFocus.current = true
    } else if (restoreFocus.current) {
      deleteButton.current?.focus()
      restoreFocus.current = false
    }
  }, [confirming])

  useEffect(() => {
    if (!confirming || deleting) return
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented) return
      event.preventDefault()
      setConfirming(false)
    }
    // Capture: escape cancels the confirm before the list's panel sees it and closes.
    window.addEventListener('keydown', onKeyDown, true)
    return () => window.removeEventListener('keydown', onKeyDown, true)
  }, [confirming, deleting])

  async function remove() {
    setDeleting(true)
    setError('')
    try {
      const response = await fetch(`/artifacts/api/files/${encodeURIComponent(artifact.id)}`, { method: 'DELETE' })
      if (!response.ok && response.status !== 404) throw new Error(errorText(response.status, await response.text()))
      onDeleted()
    } catch (error) {
      setError(failure(error))
      setDeleting(false)
    }
  }

  return (
    <>
      <p className="meta">
        <span>{artifact.mime}</span>
        <span>{size(artifact.size)}</span>
        <Time iso={artifact.created_at} />
        <span>sha256 <code title={artifact.sha256}>{artifact.sha256.slice(0, 12)}</code></span>
      </p>

      <div className="artifact-actions">
        <a className="button primary" href={artifact.download_url} download={artifact.name}>download</a>
        <MoveTo artifact={artifact} onMoved={onMoved} />
        {children}
        {confirming ? (
          <span className="confirm" role="alert">
            <span>delete this file? this cannot be undone.</span>
            <button type="button" className="button danger" onClick={() => void remove()} disabled={deleting}>{deleting ? 'deleting…' : 'delete'}</button>
            <button ref={cancelButton} type="button" className="button ghost" onClick={() => setConfirming(false)} disabled={deleting}>cancel</button>
          </span>
        ) : (
          <button ref={deleteButton} type="button" className="button ghost" onClick={() => setConfirming(true)}>delete</button>
        )}
      </div>
      <p className="form-error" role="alert">{error}</p>
      <Curl>curl -o {shellQuote(artifact.name)} {shellQuote(`${window.location.origin}${artifact.download_url}`)}</Curl>

      <div className="preview">
        <Preview artifact={artifact} />
      </div>
    </>
  )
}

function Preview({ artifact }: { artifact: Artifact }) {
  const { kind, raw_url: src, name } = artifact
  const [failed, setFailed] = useState(false)
  if (failed) return <p className="alert" role="alert">cannot load the preview. download the file to open it.</p>
  const onError = () => setFailed(true)
  switch (kind) {
    // SVG too: an <img> never runs its scripts.
    case 'image': return <img src={src} alt={name} onError={onError} />
    case 'audio': return <audio src={src} controls preload="metadata" onError={onError} />
    case 'video': return <video src={src} controls preload="metadata" playsInline onError={onError} />
    case 'pdf': return <Pdf artifact={artifact} />
    case 'text': case 'markdown': case 'json': case 'csv': return <TextPreview artifact={artifact} />
    default: return <p className="muted">no preview for this type. download it to open.</p>
  }
}

function Pdf({ artifact }: { artifact: Artifact }) {
  return (
    <>
      <iframe src={artifact.raw_url} title={`${artifact.name} preview`} />
      {/* The raw response is CSP-sandboxed; Firefox refuses to show a sandboxed pdf in a frame. */}
      <p className="muted">preview blank or blocked? <a href={artifact.raw_url} target="_blank" rel="noopener">open the pdf in a new tab</a>.</p>
    </>
  )
}

type Loaded = { text: string; truncated: boolean } | { error: string }

// Text-like kinds read at most the first megabyte, with a range request.
function TextPreview({ artifact }: { artifact: Artifact }) {
  const [loaded, setLoaded] = useState<Loaded | null>(null)
  useEffect(() => {
    const controller = new AbortController()
    void (async () => {
      try {
        const response = await fetch(artifact.raw_url, { signal: controller.signal, headers: { Range: `bytes=0-${textCap - 1}` } })
        if (!response.ok) throw new Error(`cannot load the preview (${response.status})`)
        const bytes = new Uint8Array(await response.arrayBuffer()).subarray(0, textCap)
        const truncated = artifact.size > textCap
        let text = new TextDecoder().decode(bytes)
        // A cut file ends mid-line: drop the partial last line.
        const end = text.lastIndexOf('\n')
        if (truncated && end > 0) text = text.slice(0, end + 1)
        setLoaded({ text, truncated })
      } catch (error) {
        if (!controller.signal.aborted) setLoaded({ error: error instanceof TypeError ? 'cannot reach the artifacts service.' : (error as Error).message })
      }
    })()
    return () => controller.abort()
  }, [artifact.raw_url, artifact.size])

  if (!loaded) return <p className="muted" role="status">loading preview…</p>
  if ('error' in loaded) return <p className="alert" role="alert">{loaded.error}</p>
  const note = loaded.truncated && <p className="muted">showing the first {size(textCap)} of {size(artifact.size)}. download the file to see all of it.</p>

  if (artifact.kind === 'csv') {
    const rows = parseCsv(loaded.text, rowCap + 2)
    if (rows.length > 0) {
      const [head, ...body] = rows
      const capped = body.length > rowCap
      return (
        <>
          <div className="table-scroll" tabIndex={0} role="region" aria-label={`${artifact.name} preview`}>
            <table>
              <thead><tr>{head.map((cell, i) => <th key={i} scope="col">{cell}</th>)}</tr></thead>
              <tbody>{body.slice(0, rowCap).map((row, r) => <tr key={r}>{row.map((cell, i) => <td key={i}>{cell}</td>)}</tr>)}</tbody>
            </table>
          </div>
          {capped && <p className="muted">showing the first {rowCap} rows. download the file to see all of them.</p>}
          {!capped && note}
        </>
      )
    }
  }

  let text = loaded.text
  if (artifact.kind === 'json' && !loaded.truncated) {
    try {
      text = JSON.stringify(JSON.parse(text), null, 2)
    } catch {}
  }
  return (
    <>
      <pre tabIndex={0} aria-label={`${artifact.name} preview`}>{text}</pre>
      {note}
    </>
  )
}
