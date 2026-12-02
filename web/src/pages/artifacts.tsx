import { Fragment, type ReactNode, useEffect, useRef, useState } from 'react'
import { Link, type LoaderFunctionArgs, type ShouldRevalidateFunctionArgs, useLoaderData, useNavigate, useNavigation, useRevalidator, useSearchParams } from 'react-router'
import { readJson } from '../api'
import { Icon, PageHeader } from '../AppShell'
import { ListDetail } from '../ListDetail'
import { usePrefetchTextWorker } from '../textWorker'
import { size } from '../size'
import { Time } from '../Time'
import { toast } from '../Toast'
import { Glyph, ignoreHotkey, Menu, SearchField, underModal } from '../ui'
import { useUrlSearch } from '../useUrlSearch'
import { ArtifactView } from './artifact'

export type Crumb = { id: string; name: string }
export type Folder = Crumb & { parent_id: string | null; created_at: string }
export type Artifact = {
  id: string
  name: string
  mime: string
  kind: 'image' | 'audio' | 'video' | 'pdf' | 'text' | 'markdown' | 'json' | 'csv' | 'other'
  size: number
  sha256: string
  created_at: string
  folder_id: string | null
  // Only on results of a search everywhere: the folders that hold the file, top first.
  folder_path?: Crumb[]
  raw_url: string
  download_url: string
}

export type Listing = { folders: Folder[]; path: Crumb[]; items: Artifact[]; total: number }
type Upload = { key: number; file: File; folder: string; progress?: number; state: 'waiting' | 'uploading' | 'error'; error?: string }
// A list row: a folder (listed first) or a file. Folder ids get a prefix so the two never collide in `?id=`.
type Row = { id: string; folder: Folder; file?: undefined } | { id: string; file: Artifact; folder?: undefined }

export const api = '/artifacts/api'
const pageSize = 50

const isCrumbs = (body: any) => Array.isArray(body) && body.every((crumb) => typeof crumb?.id === 'string' && typeof crumb?.name === 'string')
export const isArtifact = (body: any) => typeof body?.id === 'string' && typeof body?.name === 'string' && typeof body?.raw_url === 'string' && typeof body?.size === 'number' && typeof body?.sha256 === 'string'
export const isListing = (body: any) => Array.isArray(body?.items) && body.items.every(isArtifact) && typeof body?.total === 'number' &&
  isCrumbs(body?.folders) && isCrumbs(body?.path)

// The listing of one folder ('' is the root). A search everywhere looks in every folder instead.
// null when the folder does not exist.
export async function list(folder: string, q: string, everywhere: boolean, offset: number, limit = pageSize, signal?: AbortSignal): Promise<Listing | null> {
  const params = new URLSearchParams({ folder, q, limit: String(limit), offset: String(offset) })
  if (everywhere) params.set('everywhere', '1')
  const response = await fetch(`${api}/files?${params}`, { signal, cache: 'no-store' })
  return response.status === 404 ? null : readJson(response, isListing)
}

export const folderUrl = (id: string | null | undefined) => (id ? `/artifacts?folder=${encodeURIComponent(id)}` : '/artifacts')
// A folder's list with one row selected: the file or folder the user came from.
export const selectIn = (folder: string | null | undefined, row: string) => `${folderUrl(folder)}${folder ? '&' : '?'}id=${encodeURIComponent(row)}`

export async function loader({ request }: LoaderFunctionArgs) {
  const params = new URL(request.url).searchParams
  const q = params.get('q') ?? ''
  const folder = params.get('folder') ?? ''
  const everywhere = q !== '' && params.get('everywhere') === '1'
  const [listing, limits] = await Promise.all([
    list(folder, q, everywhere, 0, pageSize, request.signal),
    fetch(`${api}/limits`, { signal: request.signal, cache: 'no-store' }).then((r) => readJson<{ max_bytes: number }>(r, (b) => typeof b?.max_bytes === 'number')),
  ])
  return { q, folder, everywhere, listing, maxBytes: limits.max_bytes }
}

// Moving the selection (`?id=`) keeps the loaded rows and their "more" pages; other changes reload.
export function shouldRevalidate({ currentUrl, nextUrl, defaultShouldRevalidate }: ShouldRevalidateFunctionArgs) {
  const rest = (url: URL) => {
    const params = new URLSearchParams(url.search)
    params.delete('id')
    // The scope is kept without a search, where it changes nothing listed.
    if (!params.get('q')) params.delete('everywhere')
    return `${url.pathname}?${params}`
  }
  return currentUrl.search !== nextUrl.search && rest(currentUrl) === rest(nextUrl) ? false : defaultShouldRevalidate
}

// API details in the page's own words; others are shown lowercased.
const copy: [RegExp, string][] = [
  [/Use 1–100 characters/, 'use 1–100 characters: no slashes, no leading or trailing spaces, not . or ..'],
  [/already exists/, 'a folder with that name is already here.'],
  [/not empty/, 'only an empty folder can be deleted.'],
]

// The API error detail when there is one, else the status.
export function errorText(status: number, body: string) {
  try {
    const detail = JSON.parse(body).detail
    if (typeof detail === 'string' && detail) {
      return copy.find(([pattern]) => pattern.test(detail))?.[1] ?? detail.charAt(0).toLowerCase() + detail.slice(1)
    }
  } catch {}
  return `request failed (${status})`
}

export const unreachable = 'cannot reach the artifacts service. check the connection and try again.'
export const failure = (error: unknown) => (error instanceof TypeError ? unreachable : (error as Error).message)

// Send a JSON mutation; throw the API's detail text when it fails.
export async function mutate(method: string, path: string, body?: object) {
  const response = await fetch(`${api}${path}`, {
    method, ...(body && { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }),
  })
  if (!response.ok) throw new Error(errorText(response.status, await response.text()))
  return response.status === 204 ? null : response.json()
}

// One POSIX shell word: single quotes, each embedded quote as '\''.
export const shellQuote = (text: string) => `'${text.replaceAll("'", `'\\''`)}'`

// Copy a command; the note says whether it worked.
export function CopyButton({ text }: { text: string }) {
  return (
    <button type="button" className="button ghost copy" onClick={() => {
      navigator.clipboard.writeText(text).then(() => toast('copied.'), () => toast('cannot copy here. select the text and copy it.'))
    }}>copy</button>
  )
}

// Quiet, collapsed curl help for sending files from another machine. `copy` is the command as plain text.
export function Curl({ copy, children }: { copy: string; children: ReactNode }) {
  return (
    <details className="curl">
      <summary>use curl</summary>
      <pre><code>{children}</code></pre>
      <CopyButton text={copy} />
    </details>
  )
}

// The folders that hold a search-everywhere result, top first.
const where = (file: Artifact) => file.folder_path?.map(({ name }) => name).join(' / ') || 'artifacts'

export const isTsv = ({ name, mime }: Artifact) => /\.tsv$/i.test(name) || mime === 'text/tab-separated-values'

// The type label of a file: its kind, or the extension for other files.
export const kindLabel = (item: Artifact) => (isTsv(item) ? 'tsv' : item.kind === 'other' ? /\.(\w{1,8})$/.exec(item.name)?.[1].toLowerCase() ?? 'file' : item.kind)

const day = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric' })
const dayYear = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', year: 'numeric' })
const clock = new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit' })
// A short time for a list cell: the clock today, else the day; the full time is on hover.
function When({ iso }: { iso: string }) {
  const at = new Date(iso)
  const now = new Date()
  const text = at.toDateString() === now.toDateString() ? clock.format(at) : at.getFullYear() === now.getFullYear() ? day.format(at) : dayYear.format(at)
  return <time className="cell time" dateTime={iso} title={new Intl.DateTimeFormat(undefined, { dateStyle: 'full', timeStyle: 'short' }).format(at)}>{text}</time>
}

// One XMLHttpRequest per file: fetch cannot report upload progress.
function send(file: File, folder: string, progress: (fraction?: number) => void, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest()
    xhr.open('POST', `${api}/files?${new URLSearchParams({ folder })}`)
    xhr.upload.onprogress = ({ lengthComputable, loaded, total }) => {
      progress(lengthComputable && total > 0 ? Math.min(loaded / total, 1) : undefined)
    }
    xhr.onload = () => {
      let body: unknown = null
      try {
        body = JSON.parse(xhr.responseText)
      } catch {}
      if (xhr.status === 201 && isArtifact(body)) resolve()
      else reject(new Error(errorText(xhr.status, xhr.responseText)))
    }
    xhr.onerror = () => reject(new Error(unreachable))
    xhr.onabort = () => reject(new Error('upload stopped.'))
    const abort = () => xhr.abort()
    signal.addEventListener('abort', abort, { once: true })
    xhr.onloadend = () => signal.removeEventListener('abort', abort)
    const form = new FormData()
    form.append('file', file)
    xhr.send(form)
  })
}

// The page title: root > folder > subfolder, each a link; the current folder last.
// Past three entries after the root, only the last two show; the folders before them collapse to "…",
// a link to the nearest of them.
export function Crumbs({ path, current }: { path: Crumb[]; current?: ReactNode }) {
  const hidden = path.length + (current ? 1 : 0) > 3 ? path.slice(0, current ? -1 : -2) : []
  const shown = path.slice(hidden.length)
  return (
    <span className="crumbs">
      <Link to="/artifacts" aria-current={!path.length && !current ? 'page' : undefined}>artifacts</Link>
      {hidden.length > 0 && (
        <span className="crumb">
          <Glyph name="chevron" />
          <Link to={folderUrl(hidden.at(-1)!.id)} title={hidden.map(({ name }) => name).join(' / ')} aria-label={hidden.map(({ name }) => name).join(' / ')}>…</Link>
        </span>
      )}
      {shown.map((crumb, index) => (
        <span key={crumb.id} className="crumb">
          <Glyph name="chevron" />
          <Link to={folderUrl(crumb.id)} title={crumb.name} aria-current={index === shown.length - 1 && !current ? 'page' : undefined}>{crumb.name}</Link>
        </span>
      ))}
      {current && <span className="crumb"><Glyph name="chevron" /><span aria-current="page" title={typeof current === 'string' ? current : undefined}>{current}</span></span>}
    </span>
  )
}

export function Component() {
  const data = useLoaderData<typeof loader>()
  const [params, setParams] = useSearchParams()
  const navigation = useNavigation()
  const navigate = useNavigate()
  const { revalidate } = useRevalidator()
  // The selected row may not be in the new results (folders are left out of a search).
  const [query, setQuery] = useUrlSearch({ drop: ['id'] })
  // The search scope, also without a search: clearing the box keeps it for the next one.
  const everywhere = params.get('everywhere') === '1'
  const searchBox = useRef<HTMLDivElement>(null)
  usePrefetchTextWorker()
  const shown = useRef(data)
  shown.current = data
  // The loader gives the first page; "more" pages are added here until the next load.
  const [loaded, setLoaded] = useState(data)
  const [items, setItems] = useState(data.listing?.items ?? [])
  const [total, setTotal] = useState(data.listing?.total ?? 0)
  const [more, setMore] = useState<'idle' | 'loading' | string>('idle')
  // A row to focus once it renders, when the dialog that held focus closed with it (a new folder, a moved or deleted file).
  // On arrival, the row the link selects (back from a file's page).
  const focusRow = useRef<string>(params.get('id'))
  if (loaded !== data) {
    setLoaded(data)
    setItems(data.listing?.items ?? [])
    setTotal(data.listing?.total ?? 0)
    setMore('idle')
    // Another folder or search: a row still waiting for focus from the last one is not coming; the row the
    // link selects (the folder or file the user came back from) takes focus instead.
    if (data.folder !== loaded.folder || data.q !== loaded.q) focusRow.current = params.get('id')
  }
  const [uploads, setUploads] = useState<Upload[]>([])
  const [dragging, setDragging] = useState(false)
  const picker = useRef<HTMLInputElement>(null)
  const queue = useRef<Upload[]>([])
  const nextKey = useRef(0)
  const stop = useRef<AbortController>(null)
  const path = data.listing?.path ?? []
  const current = path.at(-1)

  // Leaving the page stops the upload in flight and drops the rest of the queue.
  useEffect(() => {
    const controller = new AbortController()
    stop.current = controller
    return () => {
      queue.current.length = 0
      controller.abort()
    }
  }, [])

  useEffect(() => {
    const row = focusRow.current && document.querySelector<HTMLElement>(`.list-column a[data-id="${CSS.escape(focusRow.current)}"]`)
    if (!row) return
    focusRow.current = null
    // Not when the user has moved on to another control; the panel's controls were replaced with the row's next file.
    if (document.activeElement === document.body || document.activeElement?.closest('.detail-panel')) row.focus()
  })

  // Backspace goes up one folder, as in Finder.
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Backspace' || !data.folder || ignoreHotkey(event)) return
      event.preventDefault()
      navigate(selectIn(path.at(-2)?.id, `folder-${data.folder}`))
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  })

  async function loadMore() {
    setMore('loading')
    try {
      const page = await list(data.folder, data.q, data.everywhere, items.length)
      if (shown.current !== data) return setMore('idle')
      if (!page) return setMore('this folder was deleted.')
      setItems((current) => [...current, ...page.items.filter((item) => !current.some(({ id }) => id === item.id))])
      setTotal(page.total)
      setMore('idle')
    } catch (error) {
      setMore(failure(error))
    }
  }

  function update(key: number, change: Partial<Upload>) {
    setUploads((current) => current.map((upload) => (upload.key === key ? { ...upload, ...change } : upload)))
  }

  async function upload(files: File[]) {
    if (!files.length) return
    // Files go to the folder shown when they were chosen, even if the page moves on before they are sent.
    const folder = shown.current.folder
    const batch: Upload[] = files.map((file) => ({
      key: nextKey.current++, file, folder,
      ...(file.size > data.maxBytes ? { state: 'error', error: `larger than the ${size(data.maxBytes)} limit` } : { state: 'waiting' }),
    }))
    // A new batch clears the errors of the last one.
    setUploads((current) => [...current.filter(({ state }) => state !== 'error'), ...batch])
    const idle = queue.current.length === 0
    queue.current.push(...batch.filter(({ state }) => state === 'waiting'))
    if (!idle) return
    // Upload one file at a time, so each gets the full connection and a clear progress bar.
    const signal = stop.current!.signal
    let done = 0
    while (queue.current.length) {
      const { key, file, folder } = queue.current[0]
      update(key, { state: 'uploading' })
      try {
        await send(file, folder, (progress) => update(key, { progress }), signal)
        setUploads((current) => current.filter((upload) => upload.key !== key))
        done++
      } catch (error) {
        update(key, { state: 'error', error: (error as Error).message })
      }
      queue.current.shift()
    }
    if (signal.aborted || !done) return
    toast(`uploaded ${done} file${done === 1 ? '' : 's'}.`)
    void revalidate()
  }

  // Files dropped anywhere on the page upload; the browser must not open them instead.
  useEffect(() => {
    const hasFiles = (event: DragEvent) => event.dataTransfer?.types.includes('Files') ?? false
    const over = (event: DragEvent) => {
      if (!hasFiles(event)) return
      event.preventDefault()
      setDragging(true)
    }
    const leave = (event: DragEvent) => {
      if (event.relatedTarget === null) setDragging(false)
    }
    const drop = (event: DragEvent) => {
      if (!hasFiles(event)) return
      event.preventDefault()
      setDragging(false)
      void upload([...event.dataTransfer!.files])
    }
    window.addEventListener('dragover', over)
    window.addEventListener('dragleave', leave)
    window.addEventListener('drop', drop)
    return () => {
      window.removeEventListener('dragover', over)
      window.removeEventListener('dragleave', leave)
      window.removeEventListener('drop', drop)
    }
  })

  const rows: Row[] = [
    // The search matches file names only, so its results leave the folders out.
    ...(data.q ? [] : data.listing?.folders ?? []).map((folder) => ({ id: `folder-${folder.id}`, folder })),
    ...items.map((file) => ({ id: file.id, file })),
  ]

  // A deleted or moved-away row leaves the list; the selection moves to the next row, or the previous at the end.
  function removed(id: string) {
    const index = rows.findIndex((row) => row.id === id)
    const next = rows[index + 1] ?? rows[index - 1]
    if (index >= 0 && rows[index].file) {
      setItems(items.filter((item) => item.id !== id))
      setTotal(total - 1)
    }
    focusRow.current = index >= 0 && next ? next.id : null
    setParams((current) => {
      const params = new URLSearchParams(current)
      if (index >= 0 && next) params.set('id', next.id)
      else params.delete('id')
      return params
    }, { replace: true, preventScrollReset: true })
    if (index >= 0 && rows[index].folder) void revalidate()
  }

  function moved(artifact: Artifact) {
    if (data.everywhere) void revalidate()
    else if ((artifact.folder_id ?? '') !== data.folder) removed(artifact.id)
  }

  // Changes the URL the way the search box does: in place, not as a new history entry.
  function setSearch(change: (params: URLSearchParams) => void) {
    setParams((current) => {
      const next = new URLSearchParams(current)
      change(next)
      // The selected row may not be in the new results; without a search, the folder's list does not change.
      if (current.has('q')) next.delete('id')
      return next
    }, { replace: true, preventScrollReset: true })
  }
  const setEverywhere = (on: boolean) => setSearch((params) => (on ? params.set('everywhere', '1') : params.delete('everywhere')))
  // The empty result's buttons go away with it: focus goes to the search box.
  const focusSearch = () => searchBox.current?.querySelector('input')?.focus()

  const searching = navigation.state === 'loading' && navigation.location.pathname === '/artifacts'
  // A folder, search or file on its way: a progress line under the header and a dimmed list.
  const pending = navigation.state === 'loading' && navigation.location.pathname.startsWith('/artifacts')
  const folderCount = rows.length - items.length
  const errors = uploads.filter(({ state }) => state === 'error')
  const uploadUrl = `${window.location.origin}${api}/files${data.folder ? `?folder=${data.folder}` : ''}`

  if (!data.listing) {
    return (
      <main className="artifacts">
        <title>folder not found · neenmachine</title>
        <PageHeader title={<Crumbs path={[]} current="not found" />} />
        <div className="empty-state">
          <p>this folder does not exist. it was deleted, or the link is wrong.</p>
          <Link className="button" to="/artifacts">back to artifacts</Link>
        </div>
      </main>
    )
  }

  return (
    <main className="artifacts" aria-busy={pending || undefined}>
      <title>{`${current ? current.name : 'artifacts'} · neenmachine`}</title>
      <PageHeader title={<>
        <Crumbs path={path} />
        {current && (
          // The key resets the menu when the folder changes: it must not stay open, mid-confirm, on the parent.
          <Menu key={current.id} label={`${current.name} folder actions`} icon="more">
            {(close) => <FolderActions folder={current} empty={data.q ? undefined : !folderCount && !total} onRenamed={() => { close(); void revalidate() }}
              onDeleted={() => { close(); toast(`deleted folder ${current.name}.`); navigate(folderUrl(path.at(-2)?.id), { replace: true }) }} />}
          </Menu>
        )}
      </>}>
        <div ref={searchBox} className="artifact-search" role="search">
          <SearchField value={query} onChange={setQuery} label={everywhere ? 'search all file names' : 'search file names in this folder'}
            placeholder={everywhere ? 'search everywhere' : current ? `search in ${current.name}` : 'search files'} />
          <fieldset className="segmented">
            <legend className="sr-only">search in</legend>
            {[false, true].map((all) => (
              <label key={String(all)} title={all ? 'search every folder' : 'search only this folder'}>
                <input type="radio" name="artifact-scope" checked={everywhere === all} onChange={() => setEverywhere(all)} />
                {all ? 'everywhere' : 'this folder'}
              </label>
            ))}
          </fieldset>
        </div>
        <Menu label="upload with curl" icon="terminal">
          {() => <div className="curl-help">
            <p>upload into {current ? <strong>{current.name}</strong> : 'artifacts'} from another machine:</p>
            <pre><code>curl -F file=@<var>path</var> {shellQuote(uploadUrl)}</code></pre>
            <CopyButton text={`curl -F file=@path ${shellQuote(uploadUrl)}`} />
          </div>}
        </Menu>
        <Menu key={data.folder} label="new folder" icon="folder-plus" text="new folder">
          {(close) => <NewFolder parent={data.folder} onCreated={(folder) => {
            // Focus goes to the new row, not back to this button.
            close(false)
            focusRow.current = `folder-${folder.id}`
            toast(`created folder ${folder.name}.`)
            void revalidate()
          }} />}
        </Menu>
        <button type="button" className="button primary" aria-label="upload" onClick={() => picker.current?.click()}>
          <Glyph name="upload" /><span className="label">upload</span>
        </button>
        <input ref={picker} type="file" multiple hidden onChange={(event) => {
          void upload([...(event.target.files ?? [])])
          event.target.value = ''
        }} />
      </PageHeader>
      {pending && <div className="nav-progress" aria-hidden="true" />}

      <div className="upload-strip">
        {uploads.some(({ state }) => state !== 'error') && (
          <ul className="uploads">
            {uploads.filter(({ state }) => state !== 'error').map(({ key, file, progress, state }) => (
              <li key={key}>
                <span className="upload-name">{file.name}</span>
                <progress value={state === 'waiting' ? 0 : progress} aria-label={`${file.name} upload`} />
                <span className="muted">{state === 'waiting' ? 'waiting' : progress === undefined ? 'uploading…' : `${Math.floor(progress * 100)}%`}</span>
              </li>
            ))}
          </ul>
        )}
        <div role="alert">
          {errors.length > 0 && (
            <ul className="upload-errors">
              {errors.map(({ key, file, error }) => <li key={key}><strong>{file.name}</strong> was not uploaded: {error}</li>)}
            </ul>
          )}
        </div>
      </div>

      <p className="sr-only" aria-live="polite">
        {searching ? 'searching…' : data.q ? `${total} match${total === 1 ? '' : 'es'} for “${data.q}”`
          : `${folderCount} folder${folderCount === 1 ? '' : 's'}, ${total} file${total === 1 ? '' : 's'}`}
      </p>
      {rows.length === 0 ? (
        data.q ? (
          <div className="empty-state">
            <p>no file names match “{data.q}”{data.everywhere ? ' in any folder' : current ? ` in ${current.name}` : ' in the top folder'}.</p>
            <span className="empty-actions">
              {!data.everywhere && <button type="button" className="button" onClick={() => { setEverywhere(true); focusSearch() }}>search everywhere</button>}
              <button type="button" className="button ghost" onClick={() => { setSearch((params) => params.delete('q')); focusSearch() }}>clear search</button>
            </span>
          </div>
        ) : (
          <div className="empty-state">
            <p>{current ? 'this folder is empty.' : 'no files yet.'} drop files here, upload them, or add a folder with new folder.</p>
            <span className="empty-actions">
              <button type="button" className="button" onClick={() => picker.current?.click()}><Glyph name="upload" />upload files</button>
            </span>
          </div>
        )
      ) : (
        <ListDetail
          items={rows}
          group={(row) => (row.folder ? 'folders' : data.q ? (data.everywhere ? 'matches everywhere' : 'matches') : 'files')}
          title={(row) => row.folder
            ? <><Glyph name="folder" /><span className="row-title">{row.folder.name}</span></>
            : <><Glyph name={row.file.kind} /><span className="row-text"><span className="row-title">{row.file.name}</span>
              {/* Where a narrow list has no room for the "where" column, the folder goes under the name. */}
              {data.everywhere && <span className="row-where"><span dir="ltr">{where(row.file)}</span></span>}</span></>}
          meta={(row) => row.folder ? <>
            <span className="cell kind">folder</span><span className="cell size" /><When iso={row.folder.created_at} />
          </> : <>
            {/* Cut from the start, so the nearest folder stays in view. */}
            {data.everywhere && <span className="cell where" title={where(row.file)}><span dir="ltr">{where(row.file)}</span></span>}
            <span className="cell kind">{kindLabel(row.file)}</span>
            <span className="cell size">{size(row.file.size)}</span>
            <When iso={row.file.created_at} />
          </>}
          href={(row) => (row.folder ? folderUrl(row.folder.id) : `/artifacts/${row.file.id}`)}
          link={(row) => (row.folder ? folderUrl(row.folder.id) : null)}
          panel={(id, row) => id.startsWith('folder-')
            ? row?.folder
              ? <FolderPanel key={id} folder={row.folder} onRenamed={() => void revalidate()} onDeleted={() => removed(id)} />
              : <p className="muted">folder not found. it was deleted, or the link is wrong.</p>
            : <Panel key={id} id={id} item={row?.file} onDeleted={(name) => { toast(`deleted ${name}.`); removed(id) }} onMoved={moved} />}
        >
          {items.length < total && (
            <p className="list-note">
              <button type="button" className="button ghost" onClick={() => void loadMore()} disabled={more === 'loading'}>
                {more === 'loading' ? 'loading…' : `show more (${total - items.length} left)`}
              </button>
              {more !== 'idle' && more !== 'loading' && <span role="alert"> {more}</span>}
            </p>
          )}
        </ListDetail>
      )}

      {dragging && <div className="drop-target" aria-hidden="true">drop to upload{current ? ` into ${current.name}` : ''}</div>}
    </main>
  )
}

// A new folder in the current one: a name field; the API's reason shows when it refuses the name.
function NewFolder({ parent, onCreated }: { parent: string; onCreated: (folder: Folder) => void }) {
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  return (
    <form className="menu-form" onSubmit={async (event) => {
      event.preventDefault()
      const name = new FormData(event.currentTarget).get('name') as string
      setBusy(true)
      setError('')
      try {
        onCreated(await mutate('POST', '/folders', { name, parent_id: parent || null }))
      } catch (error) {
        setError(failure(error))
        setBusy(false)
      }
    }}>
      <label htmlFor="new-folder-name">folder name</label>
      <NameInput id="new-folder-name" invalid={!!error} describedBy="new-folder-error" />
      <p id="new-folder-error" className="form-error" role="alert">{error}</p>
      <button type="submit" className="button primary" disabled={busy}>{busy ? 'creating…' : 'create folder'}</button>
    </form>
  )
}

const nameLimit = 100

// A folder name field. The browser stops typing at the limit, so a note says why.
function NameInput({ id, defaultValue, invalid, describedBy, label }: { id?: string; defaultValue?: string; invalid?: boolean; describedBy?: string; label?: string }) {
  const [length, setLength] = useState(defaultValue?.length ?? 0)
  return (
    <>
      <input id={id} className="input" name="name" aria-label={label} defaultValue={defaultValue} required maxLength={nameLimit} autoFocus={!!defaultValue}
        autoComplete="off" spellCheck={false} aria-invalid={invalid || undefined} aria-describedby={describedBy}
        onFocus={(event) => defaultValue && event.target.select()} onInput={(event) => setLength(event.currentTarget.value.length)} />
      {length >= nameLimit && <p className="muted name-limit" role="status">{nameLimit} characters is the limit.</p>}
    </>
  )
}

// Rename, or delete when empty: the panel of a selected folder and the menu of the current folder.
// `empty` is known in the folder's own menu; false offers no delete. Undefined leaves it to the API.
function FolderActions({ folder, empty, onRenamed, onDeleted }: { folder: Crumb; empty?: boolean; onRenamed: () => void; onDeleted: () => void }) {
  const [mode, setMode] = useState<'idle' | 'rename' | 'confirm'>('idle')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const renameButton = useRef<HTMLButtonElement>(null)
  const renamed = useRef(false)
  // After a save the form goes away: focus goes back to "rename", where the user started.
  useEffect(() => {
    if (mode !== 'idle' || !renamed.current) return
    renamed.current = false
    renameButton.current?.focus()
  }, [mode])

  useEffect(() => {
    if (mode === 'idle' || busy) return
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented || underModal()) return
      event.preventDefault()
      setMode('idle')
      setError('')
    }
    // Capture: escape cancels this before the panel or menu around it sees it and closes.
    window.addEventListener('keydown', onKeyDown, true)
    return () => window.removeEventListener('keydown', onKeyDown, true)
  }, [mode, busy])

  async function run(action: () => Promise<void>) {
    setBusy(true)
    setError('')
    try {
      await action()
    } catch (error) {
      setError(failure(error))
    }
    setBusy(false)
  }

  const path = `/folders/${encodeURIComponent(folder.id)}`
  return (
    <div className="folder-actions">
      {mode === 'rename' ? (
        <form className="rename" onSubmit={(event) => {
          event.preventDefault()
          const name = new FormData(event.currentTarget).get('name') as string
          void run(async () => {
            if (name !== folder.name) {
              await mutate('PATCH', path, { name })
              toast(`renamed to ${name}.`)
            }
            renamed.current = true
            setMode('idle')
            onRenamed()
          })
        }}>
          <NameInput label="folder name" defaultValue={folder.name} invalid={!!error} />
          <button type="submit" className="button primary" disabled={busy}>{busy ? 'saving…' : 'save'}</button>
          <button type="button" className="button ghost" onClick={() => { setMode('idle'); setError('') }} disabled={busy}>cancel</button>
        </form>
      ) : mode === 'confirm' ? (
        <span className="confirm">
          <span>delete this folder?</span>
          <button type="button" className="button danger" disabled={busy} onClick={() => void run(async () => {
            await mutate('DELETE', path)
            onDeleted()
          })}>{busy ? 'deleting…' : 'delete'}</button>
          {/* Focus on cancel, so enter does not delete. */}
          <button type="button" className="button ghost" autoFocus onClick={() => { setMode('idle'); setError('') }} disabled={busy}>cancel</button>
        </span>
      ) : (
        <span className="actions">
          <button ref={renameButton} type="button" className="button" onClick={() => setMode('rename')}>rename</button>
          <button type="button" className="button" disabled={empty === false} aria-describedby={empty === false ? 'folder-not-empty' : undefined}
            onClick={() => setMode('confirm')}>delete</button>
        </span>
      )}
      {mode === 'idle' && empty === false && <p id="folder-not-empty" className="muted hint">only an empty folder can be deleted.</p>}
      <p className="form-error" role="alert">{error}</p>
    </div>
  )
}

function FolderPanel({ folder, onRenamed, onDeleted }: { folder: Folder; onRenamed: () => void; onDeleted: () => void }) {
  return (
    <>
      <p className="event-kind"><Glyph name="folder" />folder</p>
      <h2 className="artifact-name">{folder.name}</h2>
      <p className="meta"><span>created <Time iso={folder.created_at} /></span></p>
      <p className="artifact-actions"><Link className="button primary" to={folderUrl(folder.id)}>open folder</Link></p>
      <FolderActions folder={folder} onRenamed={onRenamed} onDeleted={() => { toast(`deleted folder ${folder.name}.`); onDeleted() }} />
      <p className="muted hint">only an empty folder can be deleted.</p>
    </>
  )
}

// The selected file: from the loaded rows, else fetched by id (a reload on a later page, or a shared link).
function Panel({ id, item, onDeleted, onMoved }: { id: string; item?: Artifact; onDeleted: (name: string) => void; onMoved: (artifact: Artifact) => void }) {
  const [fetched, setFetched] = useState<Artifact | 'missing' | { error: string }>()
  useEffect(() => {
    if (item) return
    const controller = new AbortController()
    void (async () => {
      try {
        const response = await fetch(`${api}/files/${encodeURIComponent(id)}`, { signal: controller.signal, cache: 'no-store' })
        setFetched(response.status === 404 ? 'missing' : await readJson<Artifact>(response, isArtifact))
      } catch (error) {
        if (!controller.signal.aborted) setFetched({ error: error instanceof TypeError ? 'cannot reach the artifacts service.' : (error as Error).message })
      }
    })()
    return () => controller.abort()
  }, [id, item])

  const artifact = item ?? fetched
  if (!artifact) return <p className="muted" role="status">loading…</p>
  if (artifact === 'missing') return <p className="muted">file not found. it was deleted, or the link is wrong.</p>
  if ('error' in artifact) return <p className="alert" role="alert">{artifact.error}</p>
  return (
    <>
      <p className="event-kind"><Glyph name={artifact.kind} />{kindLabel(artifact)}</p>
      <h2 className="artifact-name">{artifact.name}</h2>
      {artifact.folder_path && (
        <p className="meta where-links">
          <span>in <Link to="/artifacts">artifacts</Link>{artifact.folder_path.map(({ id, name }) => <Fragment key={id}> / <Link to={folderUrl(id)}>{name}</Link></Fragment>)}</span>
        </p>
      )}
      <ArtifactView artifact={artifact} onDeleted={() => onDeleted(artifact.name)} onMoved={onMoved}>
        <Link className="button ghost" to={`/artifacts/${artifact.id}`} viewTransition><Icon name="page" />full page</Link>
      </ArtifactView>
    </>
  )
}
