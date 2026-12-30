import { useQuery, useQueryClient } from '@tanstack/react-query'
import { artifactQuery, listingQuery, refreshListings } from './pages/artifactsQuery'
import { failure } from './pages/artifactCommands'
import { Fragment, type ReactNode, type Ref, useEffect, useEffectEvent, useLayoutEffect, useState } from 'react'
import { Link } from 'react-router'
import { Code, languageOf } from './Code'
import type { Table } from './csv'
import { ImagePreview, VideoPreview } from './ImageViewer'
import { CodeBlock, codeSurface, ContentTable, Markdown, MarkdownCopy } from './Markdown'
import { type Artifact, folderUrl, isTsv, kindLabel, selectIn } from './pages/artifactsApi'
import { size } from './size'
import { textWorker, useTextWorker } from './textWorker'
import { Time } from './Time'
import { buttonStyle, Button, Note } from './ui'

// One file of the artifacts service, shown read-only: its name, its facts on one line, and its preview. The artifacts
// pages add their actions around these; the activity panel shows an uploaded file with ArtifactSummary.

const textCap = 1_000_000

// A file's panel header: the same on the artifacts list and in the activity panel.
export function ArtifactHead({ artifact }: { artifact: Artifact }) {
  return <h2 className="wrap-anywhere">{artifact.name}</h2>
}

// The folders above a file, with links: from the file itself after a search everywhere, else from its folder's listing.
function Where({ artifact }: { artifact: Artifact }) {
  const { folder_id: folder, folder_path: given } = artifact
  const query = useQuery({ ...listingQuery(useQueryClient(), folder ?? '', '', false, 0, 1), enabled: !!folder && !given })
  const path = given ?? (folder ? query.data?.path : [])
  return <span className="wrap-anywhere" title={path && ['artifacts', ...path.map(({ name }) => name)].join(' / ')}>
    <Link to="/artifacts">artifacts</Link>{path?.map(({ id, name }) => <Fragment key={id}> / <Link to={folderUrl(id)}><bdi>{name}</bdi></Link></Fragment>)}
  </span>
}

// A file's actions, its facts, its preview, then `more`: extra secondary content (a curl recipe). The preview reports
// the text encoding it read, so the facts name it.
export function ArtifactBody({ artifact, alone, actions, more }: { artifact: Artifact; alone?: boolean; actions: ReactNode; more?: ReactNode }) {
  const [encoding, setEncoding] = useState<{ id: string; name: string }>()
  const kind = kindLabel(artifact)
  return <>
    {actions}
    <ArtifactFacts artifact={artifact} kind={kind} encoding={encoding?.id === artifact.id ? encoding.name : undefined} />
    <div className="preview mt-[20px]">
      <Preview artifact={artifact} alone={alone} onEncoding={name => setEncoding({ id: artifact.id, name })} />
    </div>
    {more}
  </>
}

// The file's facts, one wrapping line: type (its kind only when the type does not already say it), size, added, folder,
// encoding; then its sha256, whole and copyable.
function ArtifactFacts({ artifact, kind, encoding }: { artifact: Artifact; kind: string; encoding?: string }) {
  const type = artifact.mime.toLowerCase().includes(kind) ? artifact.mime : `${kind} · ${artifact.mime}`
  return <div className="artifact-facts mt-3 grid gap-1 font-mono text-(length:--text-2xs) text-muted">
    <p className="m-0 flex flex-wrap gap-x-2 gap-y-0.5 tabular-nums [&>span+span]:before:me-2 [&>span+span]:before:content-['·']">
      <span className="wrap-anywhere">{type}</span><span>{size(artifact.size)}</span><span>added <Time iso={artifact.created_at} /></span>
      <span className="min-w-0"><Where artifact={artifact} /></span>{encoding && <span>{encoding}</span>}
    </p>
    <p className="m-0 flex min-w-0 flex-wrap items-center gap-x-2"><span>sha256</span><code className="min-w-0 select-all wrap-anywhere text-fg">{artifact.sha256}</code><MarkdownCopy source={artifact.sha256} label="copy sha256" /></p>
  </div>
}

// An uploaded file in another page's panel: its name, download, a link to it in artifacts, its details and preview.
// Moving and deleting stay on the artifacts page.
// `head` names the file until it loads, and when it cannot.
export function ArtifactSummary({ id, head }: { id: string; head: ReactNode }) {
  const query = useQuery(artifactQuery(useQueryClient(), id))
  const artifact = query.data === null ? 'missing' : query.data ?? (query.isError ? { error: failure(query.error) } : undefined)
  if (!artifact) return <>{head}<p className="text-muted" role="status">loading preview…</p></>
  if (artifact === 'missing') return <>{head}<p className="text-muted">this file was deleted.</p></>
  if ('error' in artifact) return <>{head}<p className="font-medium" role="alert">{artifact.error}</p></>
  return (
    <>
      <ArtifactHead artifact={artifact} />
      <ArtifactBody artifact={artifact} alone actions={<div className="mt-4 flex flex-wrap items-center gap-1.5">
        <a data-primitive="" data-ui="button" className={`${buttonStyle} button primary min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`} href={artifact.download_url} download={artifact.name}>download</a>
        <Link data-primitive="" data-ui="button" className={`${buttonStyle} button min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`} to={selectIn(artifact.folder_id, artifact.id)}>open in artifacts</Link>
      </div>} />
    </>
  )
}

// `alone`: the image viewer shows only this file, not its folder (opened from outside the folder's list).
// `onEncoding`: a text-like preview names the encoding it read the file in.
function Preview({ artifact, alone, onEncoding }: { artifact: Artifact; alone?: boolean; onEncoding: (name: string) => void }) {
  const { kind, raw_url: src } = artifact
  const [failed, setFailed] = useState(false)
  if (kind === 'html') return <HtmlPreview key={artifact.id} artifact={artifact} onEncoding={onEncoding} />
  if (artifact.size === 0) return <Note><p>empty file.</p></Note>
  // Only Safari decodes HEIC: elsewhere this is expected, not an error.
  if (failed && kind === 'image' && (/\.hei[cf]$/i.test(artifact.name) || /^image\/hei[cf]$/i.test(artifact.mime))) {
    return <Note><p>this browser cannot show HEIC images. download it to view.</p></Note>
  }
  if (failed) return <Note tone="danger" role="alert"><p>cannot load the preview. download the file to open it.</p></Note>
  const onError = () => setFailed(true)
  switch (kind) {
    // SVG too: an <img> never runs its scripts.
    case 'image': return <ImagePreview artifact={artifact} alone={alone} onError={onError} />
    case 'audio': return <audio className="w-full" src={src} controls preload="metadata" onError={onError} />
    case 'video': return <VideoPreview artifact={artifact} onError={onError} />
    case 'pdf': return <Pdf artifact={artifact} />
    case 'text': case 'markdown': case 'json': case 'csv': return <TextPreview artifact={artifact} onEncoding={onEncoding} />
    default: return <Note><p>no preview for this type. download it to open.</p></Note>
  }
}

function HtmlPreview({ artifact, onEncoding }: { artifact: Extract<Artifact, { kind: 'html' }>; onEncoding: (name: string) => void }) {
  return <InteractivePagePreview name={artifact.name} src={artifact.preview_url} source={<TextPreview artifact={artifact} onEncoding={onEncoding} />} />
}

function InteractivePagePreview({ name, src, source }: { name: string; src: string; source: ReactNode }) {
  const [showSource, setShowSource] = useState(false)
  const [slow, setSlow] = useState(false)
  return (
    <>
      <div className="html-preview-controls flex flex-wrap gap-x-[12px] gap-y-[6px] items-center justify-between mb-[8px]">
        {source && <div className="html-preview-modes flex flex-wrap gap-[4px]" role="group" aria-label="preview mode">
          <Button className="ghost" aria-pressed={!showSource} onClick={() => setShowSource(false)}>interactive</Button>
          <Button className="ghost" aria-pressed={showSource} onClick={() => setShowSource(true)}>source</Button>
        </div>}
        <a data-primitive="" data-ui="button" className={`${buttonStyle} button min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`} href={src} target="_blank" rel="noopener noreferrer">open live page</a>
      </div>
      {showSource ? source : <HtmlFrame key={src} title={`${name} interactive preview`} src={src} onSlow={setSlow}><FrameLoading slow={slow} /></HtmlFrame>}
    </>
  )
}

// The frame shows at once: text that arrived reads while images and media still load. `load` waits for every image
// and script, so only a frame not loaded after 8 s is slow; its owner then draws FrameLoading on an edge next to the
// frame. A failed load fires `load` too, with the browser's error in the frame.
// `frameRef` and `onLoad`: only the pages reader passes them, for its nm-bridge. Artifact previews never get a bridge.
export function HtmlFrame({ title, src, onSlow, frameRef, onLoad, children }: {
  title: string; src: string; onSlow: (slow: boolean) => void; frameRef?: Ref<HTMLIFrameElement>; onLoad?: () => void; children?: ReactNode
}) {
  const [state, setState] = useState<'loading' | 'slow' | 'loaded'>('loading')
  useEffect(() => {
    const timeout = window.setTimeout(() => setState(current => current === 'loading' ? 'slow' : current), 8_000)
    return () => window.clearTimeout(timeout)
  }, [])
  // A layout effect, so the owner's cue shows and hides in the same paint as this state.
  useLayoutEffect(() => {
    if (state !== 'slow') return
    onSlow(true)
    return () => onSlow(false)
  }, [state, onSlow])

  return (
    <div className="html-preview-frame relative grid h-[clamp(15rem,55dvh,44rem)] border border-line-soft rounded-control [.page-reader_&]:h-auto [.page-reader_&]:border-0">
      {/* `*`: WebKit does not match the default 'src' allowlist to the sandboxed frame's opaque origin. */}
      <iframe className="block w-full h-full border-0 [.preview_&]:max-w-full [.preview_&]:rounded-control [.preview_&]:focus-visible:outline-2 [.preview_&]:focus-visible:outline-fg [.preview_&]:focus-visible:-outline-offset-2" ref={frameRef} src={src} title={title} sandbox="allow-scripts" allow="fullscreen *" onLoad={() => { setState('loaded'); onLoad?.() }} />
      {children}
    </div>
  )
}

// A slow frame's cue, laid on its owner's edge (the owner is positioned) so it takes no room: the app's 2px progress
// line, and a status region that is always there, so screen readers announce the text when it fills.
export function FrameLoading({ slow }: { slow: boolean }) {
  return <>
    {slow && <span className="progress-line pointer-events-none absolute h-0.5 overflow-hidden after:absolute after:inset-y-0 after:left-0 after:w-[30%] after:bg-fg after:[animation:progress-line_1s_ease-in-out_infinite,progress-line-in_.15s_.15s_both] motion-reduce:after:w-full motion-reduce:after:[animation:progress-line-in_.15s_.15s_both] frame-loading [.html-preview-frame>&]:-top-px [.html-preview-frame>&]:-right-px [.html-preview-frame>&]:-left-px [.html-preview-frame>&]:rounded-control" aria-hidden="true" />}
    <span className="sr-only" role="status">{slow ? 'still loading' : ''}</span>
  </>
}

// The raw response is CSP-sandboxed; Firefox refuses to show a sandboxed pdf in a frame, and a blank frame cannot be
// detected: the new-tab action is always there, above the frame.
function Pdf({ artifact }: { artifact: Artifact }) {
  return (
    <>
      <div className="mb-[8px] flex justify-end">
        <a data-primitive="" data-ui="button" className={`${buttonStyle} button min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`} href={artifact.raw_url} target="_blank" rel="noopener">open in new tab</a>
      </div>
      <iframe className="block w-full h-[70vh] max-w-full border-0 rounded-control outline outline-line-soft -outline-offset-1" src={artifact.raw_url} title={`${artifact.name} preview`} />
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
function TextPreview({ artifact, onEncoding }: { artifact: Artifact; onEncoding: (name: string) => void }) {
  const client = useQueryClient()
  const [loaded, setLoaded] = useState<Loaded | null>(null)
  const latin1 = loaded && !('error' in loaded) ? loaded.latin1 : undefined
  const named = useEffectEvent(onEncoding)
  useEffect(() => { if (latin1 !== undefined) named(latin1 ? 'Windows-1252 (not UTF-8)' : 'UTF-8') }, [latin1])
  useEffect(() => {
    const controller = new AbortController()
    void (async () => {
      try {
        const response = await fetch(artifact.raw_url, { signal: controller.signal, headers: { Range: `bytes=0-${textCap - 1}` } })
        if (response.status === 404) {
          void client.invalidateQueries({ queryKey: artifactQuery(client, artifact.id).queryKey })
          void refreshListings(client)
        }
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
  }, [artifact.id, artifact.raw_url, artifact.size, client])

  if (!loaded) return <p className="text-muted" role="status">loading preview…</p>
  if ('error' in loaded) return <Note tone="danger" role="alert"><p>{loaded.error}</p></Note>
  const notes = loaded.truncated && <Note tone="warn"><p>showing the first {size(textCap)} of {size(artifact.size)}. download the file to see all of it.</p></Note>

  if (artifact.kind === 'csv' || isTsv(artifact)) return <TablePreview name={artifact.name} text={loaded.text} delimiter={isTsv(artifact) ? '\t' : ','} notes={notes} />
  if (artifact.kind === 'markdown') return <MarkdownPreview name={artifact.name} text={loaded.text} notes={notes} />

  let text = loaded.text
  let language = languageOf(artifact.name)
  if (artifact.kind === 'json' && !loaded.truncated) {
    try {
      const value: unknown = JSON.parse(text)
      text = JSON.stringify(value, null, 2)
      language = 'json'
      if (text.length > jsonTreeFrom) return <><div className={`json-tree ${codeSurface} max-h-[70vh] overflow-y-auto whitespace-pre-wrap px-3 py-2.5`} tabIndex={0} role="region" aria-label={`${artifact.name} preview`}><JsonValue value={value} depth={0} /></div>{notes}</>
    } catch {}
  }
  return (
    <>
      <CodeBlock bounded label={`${artifact.name} preview`}><Code text={text} language={language} /></CodeBlock>
      {notes}
    </>
  )
}

// The worker parses the file and cuts the table (see previewTable); past its deadline the file shows as text.
function TablePreview({ name, text, delimiter, notes }: { name: string; text: string; delimiter: string; notes: ReactNode }) {
  const table = useTextWorker<Table>((done) => textWorker.table(text, delimiter, done), text, delimiter)
  if (table === undefined) return <p className="text-muted" role="status" aria-busy="true">loading preview…</p>
  if (table === null || table.rows.length === 0) return <>
    {table === null && <Note tone="warn"><p>cannot show this table right now; showing it as text.</p></Note>}
    <CodeBlock bounded label={`${name} preview`}><code>{text}</code></CodeBlock>
    {notes}
  </>
  const [head, ...body] = table.rows
  return (
    <>
      <div className="max-h-[70vh] overflow-y-auto border border-line-soft rounded-control" tabIndex={0} role="region" aria-label={`${name} preview`}>
        <ContentTable stickyHead className="[&_:is(th,td)]:whitespace-pre-wrap">
          <thead><tr>{head.map((cell, i) => <th key={i} scope="col">{cell}</th>)}</tr></thead>
          <tbody>{body.map((row, r) => <tr key={r}>{row.map((cell, i) => <td key={i}>{cell}</td>)}</tr>)}</tbody>
        </ContentTable>
      </div>
      {table.cut && <Note tone="warn"><p>showing the first {table.cells.toLocaleString('en')} cells ({body.length} rows, {head.length} columns). download the file to see all of it.</p></Note>}
      {notes}
    </>
  )
}

function MarkdownPreview({ name, text, notes }: { name: string; text: string; notes: ReactNode }) {
  const [source, setSource] = useState(false)
  return <>
    <div className="preview-mode mb-3">
      <Button className="ghost min-h-target-coarse" aria-pressed={source} onClick={() => setSource(!source)}>{source ? 'show rendered' : 'show source'}</Button>
    </div>
    {source ? <CodeBlock bounded label={`${name} source`}><Code text={text} language="markdown" /></CodeBlock> : <Markdown text={text} />}
    {notes}
  </>
}

const entryCap = 500
// The first two levels render open: below the root, fewer entries, so a 500 x 500 array stays small.
const openEntryCap = 100
// Below the second level, a branch with more than this many values folds; a smaller one shows open.
const foldFrom = 12

// The values in a branch, counted up to `limit`: past it, the count stops.
function weight(value: unknown, limit: number): number {
  if (value === null || typeof value !== 'object') return 1
  let count = 1
  for (const item of Array.isArray(value) ? value : Object.values(value)) {
    count += weight(item, limit - count)
    if (count > limit) break
  }
  return count
}

// One JSON value. Large objects and arrays below the second level fold, closed, and render their entries only
// when opened, so a large file stays fast. Each container shows at most `entryCap` entries (`openEntryCap` at depth 1).
function JsonValue({ value, depth }: { value: unknown; depth: number }): ReactNode {
  if (value === null || typeof value !== 'object') return <span className={`json-${value === null ? 'null' : typeof value} ${typeof value === 'string' ? 'text-(--hl-string)' : 'text-(--hl-literal)'}`}>{JSON.stringify(value)}</span>
  const array = Array.isArray(value)
  const entries = array ? value.map((item, i) => [i, item] as const) : Object.entries(value)
  const [open, close] = array ? ['[', ']'] : ['{', '}']
  if (entries.length === 0) return `${open}${close}`
  const cap = depth === 1 ? openEntryCap : entryCap
  const body = () => <div className="json-body pl-[min(4%,1.25rem)]">
    {entries.slice(0, cap).map(([key, item]) => <div key={key}>
      {!array && <><span className="json-key text-(--hl-attr)">{JSON.stringify(key)}</span>: </>}<JsonValue value={item} depth={depth + 1} />
    </div>)}
    {entries.length > cap && <div className="text-muted">… {entries.length - cap} more</div>}
  </div>
  if (depth < 2 || weight(value, foldFrom) <= foldFrom) return <>{open}{body()}{close}</>
  return <Fold summary={`${open} ${entries.length} ${array ? (entries.length === 1 ? 'item' : 'items') : (entries.length === 1 ? 'key' : 'keys')} ${close}`}>{body}</Fold>
}

function Fold({ summary, children }: { summary: string; children: () => ReactNode }) {
  const [open, setOpen] = useState(false)
  return <details className="inline" onToggle={(event) => setOpen(event.currentTarget.open)}><summary className="inline cursor-pointer text-muted before:content-['▸_'] [:open>&]:text-fg [:open>&]:before:content-['▾_']">{summary}</summary>{open && children()}</details>
}
