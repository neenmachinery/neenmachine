import { type ReactNode, useEffect, useRef, useState } from 'react'
import { Link, type LoaderFunctionArgs, useLoaderData, useNavigate, useRevalidator } from 'react-router'
import { readJson } from '../api'
import { ImagePreview, VideoPreview } from '../ImageViewer'
import { PageHeader } from '../AppShell'
import { parseCsv } from '../csv'
import { size } from '../size'
import { Time } from '../Time'
import { Glyph, Menu } from '../ui'
import { type Artifact, type Crumb, type Listing, Crumbs, Curl, errorText, failure, folderUrl, isArtifact, kindLabel, list, mutate, shellQuote } from './artifacts'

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
        <p className="event-kind"><Glyph name={artifact.kind} />{kindLabel(artifact)}</p>
        <h2 className="artifact-name">{artifact.name}</h2>
        <ArtifactView key={artifact.id} artifact={artifact} onMoved={() => void revalidate()}
          onDeleted={() => navigate(folderUrl(artifact.folder_id), { replace: true, viewTransition: true })} />
      </article>
    </main>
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

  const loaded = listing && !('error' in listing)
  const path = loaded ? listing.path : []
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
      {here && loaded ? <p className="muted picker-note">already in {name}</p> : (
        <button type="button" className="button primary" disabled={busy || !loaded} onClick={() => void move()}>
          {busy ? 'moving…' : `move to ${name}`}
        </button>
      )}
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
  const { kind, raw_url: src } = artifact
  const [failed, setFailed] = useState(false)
  if (failed) return <p className="alert" role="alert">cannot load the preview. download the file to open it.</p>
  const onError = () => setFailed(true)
  switch (kind) {
    // SVG too: an <img> never runs its scripts.
    case 'image': return <ImagePreview artifact={artifact} onError={onError} />
    case 'audio': return <audio src={src} controls preload="metadata" onError={onError} />
    case 'video': return <VideoPreview artifact={artifact} onError={onError} />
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
