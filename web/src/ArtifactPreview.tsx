import { Fragment, type ReactNode, useEffect, useState } from 'react'
import { Link } from 'react-router'
import { readJson } from './api'
import { Code, languageOf } from './Code'
import type { Table } from './csv'
import { ImagePreview, VideoPreview } from './ImageViewer'
import { Markdown } from './Markdown'
import { type Artifact, type Crumb, api, folderUrl, isArtifact, isTsv, kindLabel, list, selectIn } from './pages/artifactsApi'
import { size } from './size'
import { textWorker, useTextWorker } from './textWorker'
import { Time } from './Time'
import { Glyph } from './ui'

// One file of the artifacts service, shown read-only: its facts and its preview. The artifacts pages
// add their actions around these; the activity panel shows an uploaded file with ArtifactSummary.

const textCap = 1_000_000

// A file by id: undefined while loading, 'missing' once deleted. Pass `item` when it is already loaded: it is
// shown without a fetch. Either way the file is checked again when the page comes back into view, so a file
// deleted meanwhile (in another tab, with curl) shows as deleted.
export function useArtifact(id: string, item?: Artifact) {
  const [fetched, setFetched] = useState<{ id: string; file: Artifact | 'missing' | { error: string } }>()
  // Checks of this file since it was shown: a given item is fetched only from the first one.
  const [check, setCheck] = useState({ id, count: 0 })
  const checks = check.id === id ? check.count : 0
  useEffect(() => {
    // A tab return fires both events: check once.
    let last = 0
    const recheck = () => {
      if (document.visibilityState !== 'visible' || Date.now() - last < 1000) return
      last = Date.now()
      setCheck((from) => ({ id, count: (from.id === id ? from.count : 0) + 1 }))
    }
    window.addEventListener('focus', recheck)
    document.addEventListener('visibilitychange', recheck)
    return () => {
      window.removeEventListener('focus', recheck)
      document.removeEventListener('visibilitychange', recheck)
    }
  }, [id])
  useEffect(() => {
    if (item && !checks) return
    const controller = new AbortController()
    void (async () => {
      try {
        const response = await fetch(`${api}/files/${encodeURIComponent(id)}`, { signal: controller.signal, cache: 'no-store' })
        const file = response.status === 404 ? 'missing' : await readJson<Artifact>(response, isArtifact)
        setFetched({ id, file })
      } catch (error) {
        const failed = { error: error instanceof TypeError ? 'cannot reach the artifacts service.' : (error as Error).message }
        // A failed check keeps the file shown; only a 404 says it is gone.
        if (!controller.signal.aborted) setFetched((from) => (from?.id === id ? from : { id, file: failed }))
      }
    })()
    return () => controller.abort()
  }, [id, item, checks])
  const file = fetched?.id === id ? fetched.file : undefined
  return item && file !== 'missing' ? item : file
}

// A file's panel header: the same on the artifacts list and in the activity panel.
export function ArtifactHead({ artifact }: { artifact: Artifact }) {
  return (
    <>
      <p className="event-kind"><Glyph name={artifact.kind} />{kindLabel(artifact)}</p>
      <h2 className="artifact-name">{artifact.name}</h2>
    </>
  )
}

export function ArtifactMeta({ artifact }: { artifact: Artifact }) {
  return (
    <p className="meta">
      <span>{artifact.mime}</span>
      <span>{size(artifact.size)}</span>
      <Time iso={artifact.created_at} />
      <span>sha256 <code title={artifact.sha256}>{artifact.sha256.slice(0, 12)}</code></span>
    </p>
  )
}

// The folders above a file, with links: from the file itself after a search everywhere, else from its folder's listing.
export function Where({ artifact }: { artifact: Artifact }) {
  const [fetched, setFetched] = useState<{ folder: string; path: Crumb[] }>()
  const { folder_id: folder, folder_path: given } = artifact
  // Derived on each render, so a move (which updates the row) shows the new folder at once.
  const path = given ?? (folder ? (fetched?.folder === folder ? fetched.path : undefined) : [])
  useEffect(() => {
    if (given || !folder) return
    const controller = new AbortController()
    list(folder, '', false, 0, 1, controller.signal).then((listing) => setFetched({ folder, path: listing?.path ?? [] }), () => {})
    return () => controller.abort()
  }, [folder, given])
  return (
    <p className="meta where-links">
      <span title={path && ['artifacts', ...path.map(({ name }) => name)].join(' / ')}>in <Link to="/artifacts">artifacts</Link>{path?.map(({ id, name }) => <Fragment key={id}> / <Link to={folderUrl(id)}><bdi>{name}</bdi></Link></Fragment>)}</span>
    </p>
  )
}

// An uploaded file in another page's panel: facts, download, a link to it in artifacts, and the preview.
// Moving and deleting stay on the artifacts page.
// `head` names the file until it loads, and when it cannot.
export function ArtifactSummary({ id, head }: { id: string; head: ReactNode }) {
  const artifact = useArtifact(id)
  if (!artifact) return <>{head}<p className="muted" role="status">loading preview…</p></>
  if (artifact === 'missing') return <>{head}<p className="muted">this file was deleted.</p></>
  if ('error' in artifact) return <>{head}<p className="alert" role="alert">{artifact.error}</p></>
  return (
    <>
      <ArtifactHead artifact={artifact} />
      <Where artifact={artifact} />
      <ArtifactMeta artifact={artifact} />
      <div className="artifact-actions">
        <a className="button primary" href={artifact.download_url} download={artifact.name}>download</a>
        <Link className="button" to={selectIn(artifact.folder_id, artifact.id)}>open in artifacts</Link>
      </div>
      <div className="preview">
        <Preview artifact={artifact} alone />
      </div>
    </>
  )
}

// `alone`: the image viewer shows only this file, not its folder (opened from outside the folder's list).
export function Preview({ artifact, alone }: { artifact: Artifact; alone?: boolean }) {
  const { kind, raw_url: src } = artifact
  const [failed, setFailed] = useState(false)
  if (kind === 'html') return <HtmlPreview key={artifact.id} artifact={artifact} />
  if (artifact.size === 0) return <p className="muted">empty file.</p>
  // Only Safari decodes HEIC: elsewhere this is expected, not an error.
  if (failed && kind === 'image' && (/\.hei[cf]$/i.test(artifact.name) || /^image\/hei[cf]$/i.test(artifact.mime))) {
    return <p className="muted">this browser cannot show HEIC images. download it to view.</p>
  }
  if (failed) return <p className="alert" role="alert">cannot load the preview. download the file to open it.</p>
  const onError = () => setFailed(true)
  switch (kind) {
    // SVG too: an <img> never runs its scripts.
    case 'image': return <ImagePreview artifact={artifact} alone={alone} onError={onError} />
    case 'audio': return <audio src={src} controls preload="metadata" onError={onError} />
    case 'video': return <VideoPreview artifact={artifact} onError={onError} />
    case 'pdf': return <Pdf artifact={artifact} />
    case 'text': case 'markdown': case 'json': case 'csv': return <TextPreview artifact={artifact} />
    default: return <p className="muted">no preview for this type. download it to open.</p>
  }
}

function HtmlPreview({ artifact }: { artifact: Extract<Artifact, { kind: 'html' }> }) {
  return <InteractivePagePreview name={artifact.name} src={artifact.preview_url} source={<TextPreview artifact={artifact} />} />
}

export function InteractivePagePreview({ name, src, source, actions }: { name: string; src: string; source?: ReactNode; actions?: ReactNode }) {
  const [showSource, setShowSource] = useState(false)
  return (
    <>
      <div className="html-preview-controls">
        {source && <div className="html-preview-modes" role="group" aria-label="preview mode">
          <button type="button" className="button ghost toggle" aria-pressed={!showSource} onClick={() => setShowSource(false)}>interactive</button>
          <button type="button" className="button ghost toggle" aria-pressed={showSource} onClick={() => setShowSource(true)}>source</button>
        </div>}
        <a className="button" href={src} target="_blank" rel="noopener noreferrer">open in new tab</a>
        {actions}
      </div>
      {showSource ? source : <HtmlFrame key={src} name={name} src={src} canShowSource={!!source} />}
    </>
  )
}

function HtmlFrame({ name, src, canShowSource }: { name: string; src: string; canShowSource: boolean }) {
  const [state, setState] = useState<'checking' | 'loading' | 'ready' | 'failed'>('checking')
  useEffect(() => {
    const controller = new AbortController()
    const timeout = window.setTimeout(() => {
      controller.abort()
      setState(current => current === 'ready' ? current : 'failed')
    }, 15_000)
    // Frame load events also fire on failure. Check network reachability without reading the
    // cross-origin response. HTTP errors are shown by the pages listener in the frame itself.
    fetch(src, { method: 'HEAD', mode: 'no-cors', credentials: 'omit', cache: 'no-store', signal: controller.signal })
      .then(() => { if (!controller.signal.aborted) setState('loading') }, () => {
        if (!controller.signal.aborted) setState('failed')
      })
    return () => {
      window.clearTimeout(timeout)
      controller.abort()
    }
  }, [src])

  if (state === 'failed') return <p className="alert" role="alert">cannot load the interactive preview. {canShowSource ? 'switch to source or try opening it in a new tab.' : 'try opening it in a new tab.'}</p>
  return (
    <div className="html-preview-frame">
      {state !== 'ready' && <p className="muted" role="status">loading interactive preview…</p>}
      {state !== 'checking' && <iframe src={src} title={`${name} interactive preview`} sandbox="allow-scripts"
        hidden={state !== 'ready'} onLoad={() => setState(current => current === 'loading' ? 'ready' : current)} />}
    </div>
  )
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
