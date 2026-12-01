import { type ReactNode, useEffect, useRef, useState } from 'react'
import { Link, type LoaderFunctionArgs, useLoaderData, useNavigate, useRevalidator } from 'react-router'
import { readJson } from '../api'
import { ImagePreview, VideoPreview } from '../ImageViewer'
import { PageHeader } from '../AppShell'
import { Code, languageOf } from '../Code'
import type { Table } from '../csv'
import { Markdown } from '../Markdown'
import { size } from '../size'
import { textWorker, useTextWorker } from '../textWorker'
import { Time } from '../Time'
import { toast } from '../Toast'
import { Glyph, ignoreHotkey, Menu, underModal } from '../ui'
import { type Artifact, type Crumb, type Listing, Crumbs, Curl, errorText, failure, folderUrl, isArtifact, kindLabel, list, mutate, selectIn, shellQuote } from './artifacts'

const textCap = 1_000_000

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
  const heading = useRef<HTMLHeadingElement>(null)
  const id = data?.artifact.id
  // The files in this file's folder, fetched once per file on the first j/k or delete.
  // shortcut: only the folder's first 200 files (the API page limit); page through them if folders grow past that.
  const siblings = useRef<Promise<Artifact[]>>(undefined)
  const loadSiblings = (folder: string | null | undefined) =>
    (siblings.current ??= list(folder ?? '', '', false, 0, 200).then((listing) => listing?.items ?? []))

  // A new file's page starts with focus on its name, not on the body.
  useEffect(() => heading.current?.focus({ preventScroll: true }), [id])

  // Escape goes back to the file's folder with the file selected; j/k open the next or previous file there.
  useEffect(() => {
    if (!data) return
    const { artifact } = data
    siblings.current = undefined
    const onKeyDown = (event: KeyboardEvent) => {
      if (ignoreHotkey(event)) return
      if (event.key === 'Escape') {
        event.preventDefault()
        navigate(selectIn(artifact.folder_id, artifact.id), { viewTransition: true })
        return
      }
      const step = { j: 1, k: -1 }[event.key]
      if (!step) return
      event.preventDefault()
      void loadSiblings(artifact.folder_id).then((items) => {
        const next = items[items.findIndex((item) => item.id === artifact.id) + step]
        if (next) navigate(`/artifacts/${next.id}`, { replace: true })
      }, () => toast('cannot reach the artifacts service.'))
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [data, navigate])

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
        <h2 ref={heading} tabIndex={-1} className="artifact-name">{artifact.name}</h2>
        <ArtifactView key={artifact.id} artifact={artifact} onMoved={() => void revalidate()}
          onDeleted={() => {
            toast(`deleted ${artifact.name}.`)
            // Back to the folder with the next file selected and focused (the previous at the end, the first
            // when the list was fetched after the delete).
            const back = (next?: Artifact) => navigate(next ? selectIn(artifact.folder_id, next.id) : folderUrl(artifact.folder_id), { replace: true, viewTransition: true })
            loadSiblings(artifact.folder_id).then((items) => {
              const index = items.findIndex((item) => item.id === artifact.id)
              back(index < 0 ? items[0] : items[index + 1] ?? items[index - 1])
            }, () => back())
          }} />
      </article>
    </main>
  )
}

// Move a file: browse the folders from the file's own, then move it into the folder shown.
// The note offers undo: the file moves back to where it was.
function MoveTo({ artifact, onMoved }: { artifact: Artifact; onMoved: (artifact: Artifact) => void }) {
  // The router's revalidate: it still works after this panel is gone.
  const { revalidate } = useRevalidator()
  return (
    <Menu label="move to folder" icon="move" text="move to">
      {(close) => <FolderPicker artifact={artifact} onMoved={(moved, to) => {
        close()
        onMoved(moved)
        toast(`moved ${artifact.name} to ${to}.`, { label: 'undo', run: () => {
          mutate('PATCH', `/files/${encodeURIComponent(artifact.id)}`, { folder_id: artifact.folder_id })
            .then(() => { toast(`moved ${artifact.name} back.`); void revalidate() }, (error) => toast(failure(error)))
        } })
      }} />}
    </Menu>
  )
}

function FolderPicker({ artifact, onMoved }: { artifact: Artifact; onMoved: (artifact: Artifact, to: string) => void }) {
  const [at, setAt] = useState(artifact.folder_id ?? '')
  const picker = useRef<HTMLDivElement>(null)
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
  const name = path.at(-1)?.name ?? 'artifacts'

  // Each folder shown takes focus at its first entry, so the keys keep their place while browsing.
  useEffect(() => {
    if (!listing) return
    const first = ['.picker-list button', '.picker-head button', '.button.primary:not(:disabled)'].map((selector) => picker.current?.querySelector<HTMLElement>(selector))
    first.find(Boolean)?.focus()
  }, [listing])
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
    <div ref={picker} className="picker">
      <p className="picker-head">
        {at ? <button type="button" className="icon-button" aria-label="up one folder" title="up one folder"
          onClick={() => setAt(path.at(-2)?.id ?? '')}><Glyph name="up" /></button> : <Glyph name="folder" />}
        <span className="row-title">{at ? path.map(({ name }) => name).join(' / ') || '…' : 'artifacts'}</span>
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
export function ArtifactView({ artifact, onDeleted, onMoved, children }: { artifact: Artifact; onDeleted: () => void; onMoved: (artifact: Artifact) => void; children?: ReactNode }) {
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
      if (event.key !== 'Escape' || event.defaultPrevented || underModal()) return
      event.preventDefault()
      setConfirming(false)
    }
    // Capture: escape cancels the confirm before the list's panel sees it and closes.
    window.addEventListener('keydown', onKeyDown, true)
    return () => window.removeEventListener('keydown', onKeyDown, true)
  }, [confirming, deleting])

  const download = `curl -o ${shellQuote(artifact.name)} ${shellQuote(`${window.location.origin}${artifact.download_url}`)}`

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
      <Curl copy={download}>{download}</Curl>

      <div className="preview">
        <Preview artifact={artifact} />
      </div>
    </>
  )
}

function Preview({ artifact }: { artifact: Artifact }) {
  const { kind, raw_url: src } = artifact
  const [failed, setFailed] = useState(false)
  if (artifact.size === 0) return <p className="muted">empty file.</p>
  // Only Safari decodes HEIC: elsewhere this is expected, not an error.
  if (failed && kind === 'image' && (/\.hei[cf]$/i.test(artifact.name) || /^image\/hei[cf]$/i.test(artifact.mime))) {
    return <p className="muted">this browser cannot show HEIC images. download it to view.</p>
  }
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

type Loaded = { text: string; truncated: boolean; latin1: boolean } | { error: string }

// Text not valid as UTF-8 is read as Windows-1252, the usual superset of Latin-1.
function decode(bytes: Uint8Array, truncated: boolean) {
  try {
    // stream: a multibyte character cut at the 1 MB cap is not an error; at the real end of a file it is.
    return { text: new TextDecoder('utf-8', { fatal: true }).decode(bytes, { stream: truncated }), latin1: false }
  } catch {
    return { text: new TextDecoder('windows-1252').decode(bytes), latin1: true }
  }
}

const isTsv = ({ name, mime }: Artifact) => /\.tsv$/i.test(name) || mime === 'text/tab-separated-values'
// Above this, JSON shows as a folding tree instead of one long block.
const jsonTreeFrom = 20_000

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
        let { text, latin1 } = decode(bytes, truncated)
        // A cut file ends mid-line: drop the partial last line (looked for in the last 4 KiB only).
        const from = Math.max(0, text.length - 4096)
        const end = truncated ? text.slice(from).lastIndexOf('\n') : -1
        if (end >= 0 && from + end > 0) text = text.slice(0, from + end + 1)
        setLoaded({ text, truncated, latin1 })
      } catch (error) {
        if (!controller.signal.aborted) setLoaded({ error: error instanceof TypeError ? 'cannot reach the artifacts service.' : (error as Error).message })
      }
    })()
    return () => controller.abort()
  }, [artifact.raw_url, artifact.size])

  if (!loaded) return <p className="muted" role="status">loading preview…</p>
  if ('error' in loaded) return <p className="alert" role="alert">{loaded.error}</p>
  const notes = <>
    {loaded.latin1 && <p className="muted">this file is not UTF-8; it is shown as Windows-1252 (Latin-1).</p>}
    {loaded.truncated && <p className="muted">showing the first {size(textCap)} of {size(artifact.size)}. download the file to see all of it.</p>}
  </>

  if (artifact.kind === 'csv' || isTsv(artifact)) return <TablePreview name={artifact.name} text={loaded.text} delimiter={isTsv(artifact) ? '\t' : ','} notes={notes} />
  if (artifact.kind === 'markdown') return <MarkdownPreview name={artifact.name} text={loaded.text} notes={notes} />

  let text = loaded.text
  let language = languageOf(artifact.name)
  if (artifact.kind === 'json' && !loaded.truncated) {
    try {
      const value: unknown = JSON.parse(text)
      text = JSON.stringify(value, null, 2)
      language = 'json'
      if (text.length > jsonTreeFrom) return <><div className="json-tree" tabIndex={0} role="region" aria-label={`${artifact.name} preview`}><JsonValue value={value} depth={0} /></div>{notes}</>
    } catch {}
  }
  return (
    <>
      <pre tabIndex={0} aria-label={`${artifact.name} preview`}><Code text={text} language={language} /></pre>
      {notes}
    </>
  )
}

// The worker parses the file and cuts the table (see previewTable); past its deadline the file shows as text.
function TablePreview({ name, text, delimiter, notes }: { name: string; text: string; delimiter: string; notes: ReactNode }) {
  const table = useTextWorker<Table>((done) => textWorker.table(text, delimiter, done), text, delimiter)
  if (table === undefined) return <p className="muted" role="status" aria-busy="true">loading preview…</p>
  if (table === null || table.rows.length === 0) return <>
    {table === null && <p className="muted">cannot show this table right now; showing it as text.</p>}
    <pre tabIndex={0} aria-label={`${name} preview`}><code>{text}</code></pre>
    {notes}
  </>
  const [head, ...body] = table.rows
  return (
    <>
      <div className="table-scroll" tabIndex={0} role="region" aria-label={`${name} preview`}>
        <table>
          <thead><tr>{head.map((cell, i) => <th key={i} scope="col">{cell}</th>)}</tr></thead>
          <tbody>{body.map((row, r) => <tr key={r}>{row.map((cell, i) => <td key={i}>{cell}</td>)}</tr>)}</tbody>
        </table>
      </div>
      {table.cut && <p className="muted">showing the first {table.cells.toLocaleString('en')} cells ({body.length} rows, {head.length} columns). download the file to see all of it.</p>}
      {notes}
    </>
  )
}

function MarkdownPreview({ name, text, notes }: { name: string; text: string; notes: ReactNode }) {
  const [source, setSource] = useState(false)
  return <>
    <p className="preview-mode">
      <button type="button" className="text-action" aria-pressed={source} onClick={() => setSource(!source)}>{source ? 'show rendered' : 'show source'}</button>
    </p>
    {source ? <pre tabIndex={0} aria-label={`${name} source`}><Code text={text} language="markdown" /></pre> : <Markdown text={text} />}
    {notes}
  </>
}

const entryCap = 500
// The first two levels render open: below the root, fewer entries, so a 500 x 500 array stays small.
const openEntryCap = 100

// One JSON value. Objects and arrays below the second level fold, closed, and render their entries only
// when opened, so a large file stays fast. Each container shows at most `entryCap` entries (`openEntryCap` at depth 1).
function JsonValue({ value, depth }: { value: unknown; depth: number }): ReactNode {
  if (value === null || typeof value !== 'object') return <span className={`json-${value === null ? 'null' : typeof value}`}>{JSON.stringify(value)}</span>
  const array = Array.isArray(value)
  const entries = array ? value.map((item, i) => [i, item] as const) : Object.entries(value)
  const [open, close] = array ? ['[', ']'] : ['{', '}']
  if (entries.length === 0) return `${open}${close}`
  const cap = depth === 1 ? openEntryCap : entryCap
  const body = () => <div className="json-body">
    {entries.slice(0, cap).map(([key, item]) => <div key={key}>
      {!array && <><span className="json-key">{JSON.stringify(key)}</span>: </>}<JsonValue value={item} depth={depth + 1} />
    </div>)}
    {entries.length > cap && <div className="muted">… {entries.length - cap} more</div>}
  </div>
  if (depth < 2) return <>{open}{body()}{close}</>
  return <Fold summary={`${open} ${entries.length} ${array ? (entries.length === 1 ? 'item' : 'items') : (entries.length === 1 ? 'key' : 'keys')} ${close}`}>{body}</Fold>
}

function Fold({ summary, children }: { summary: string; children: () => ReactNode }) {
  const [open, setOpen] = useState(false)
  return <details onToggle={(event) => setOpen(event.currentTarget.open)}><summary>{summary}</summary>{open && children()}</details>
}
