import { type ReactNode, useEffect, useRef, useState } from 'react'
import { Link, type LoaderFunctionArgs, type ShouldRevalidateFunctionArgs, useLoaderData, useNavigation, useRevalidator, useSearchParams } from 'react-router'
import { readJson } from '../api'
import { ListDetail } from '../ListDetail'
import { Ago } from '../Time'
import { ArtifactView } from './artifact'

export type Artifact = {
  id: string
  name: string
  mime: string
  kind: 'image' | 'audio' | 'video' | 'pdf' | 'text' | 'markdown' | 'json' | 'csv' | 'other'
  size: number
  sha256: string
  created_at: string
  raw_url: string
  download_url: string
}

type Listing = { items: Artifact[]; total: number }
type Upload = { key: number; file: File; progress?: number; state: 'waiting' | 'uploading' | 'error'; error?: string }

const api = '/artifacts/api'
const pageSize = 50

export const isArtifact = (body: any) => typeof body?.id === 'string' && typeof body?.name === 'string' && typeof body?.raw_url === 'string' && typeof body?.size === 'number' && typeof body?.sha256 === 'string'
const isListing = (body: any) => Array.isArray(body?.items) && body.items.every(isArtifact) && typeof body?.total === 'number'

async function list(q: string, offset: number, signal?: AbortSignal): Promise<Listing> {
  const params = new URLSearchParams({ q, limit: String(pageSize), offset: String(offset) })
  return readJson(await fetch(`${api}/files?${params}`, { signal, cache: 'no-store' }), isListing)
}

export async function loader({ request }: LoaderFunctionArgs) {
  const q = new URL(request.url).searchParams.get('q') ?? ''
  const [listing, limits] = await Promise.all([
    list(q, 0, request.signal),
    fetch(`${api}/limits`, { signal: request.signal, cache: 'no-store' }).then((r) => readJson<{ max_bytes: number }>(r, (b) => typeof b?.max_bytes === 'number')),
  ])
  return { q, ...listing, maxBytes: limits.max_bytes }
}

// Moving the selection (`?id=`) keeps the loaded rows and their "more" pages; other changes reload.
export function shouldRevalidate({ currentUrl, nextUrl, defaultShouldRevalidate }: ShouldRevalidateFunctionArgs) {
  const rest = (url: URL) => {
    const params = new URLSearchParams(url.search)
    params.delete('id')
    return `${url.pathname}?${params}`
  }
  return currentUrl.search !== nextUrl.search && rest(currentUrl) === rest(nextUrl) ? false : defaultShouldRevalidate
}

const units = ['kilobyte', 'megabyte', 'gigabyte', 'terabyte']
// Decimal units, as Finder shows them: "820 B", "3.8 kB", "2.1 GB".
export function size(bytes: number) {
  if (bytes < 1000) return `${bytes} B`
  const power = Math.min(Math.floor(Math.log10(bytes) / 3), units.length)
  return new Intl.NumberFormat(undefined, { style: 'unit', unit: units[power - 1], unitDisplay: 'short', maximumFractionDigits: 1 }).format(bytes / 1000 ** power)
}

// The API error detail when there is one, else the status.
export function errorText(status: number, body: string) {
  try {
    const detail = JSON.parse(body).detail
    if (typeof detail === 'string' && detail) return detail
  } catch {}
  return `request failed (${status})`
}

// One POSIX shell word: single quotes, each embedded quote as '\''.
export const shellQuote = (text: string) => `'${text.replaceAll("'", `'\\''`)}'`

// Quiet, collapsed curl help for sending files from another machine.
export function Curl({ children }: { children: ReactNode }) {
  return (
    <details className="curl">
      <summary>use curl</summary>
      <pre><code>{children}</code></pre>
    </details>
  )
}

// One XMLHttpRequest per file: fetch cannot report upload progress.
function send(file: File, progress: (fraction?: number) => void, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest()
    xhr.open('POST', `${api}/files`)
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
    xhr.onerror = () => reject(new Error('cannot reach the artifacts service. check the connection and try again.'))
    xhr.onabort = () => reject(new Error('upload stopped.'))
    const abort = () => xhr.abort()
    signal.addEventListener('abort', abort, { once: true })
    xhr.onloadend = () => signal.removeEventListener('abort', abort)
    const form = new FormData()
    form.append('file', file)
    xhr.send(form)
  })
}

export function Component() {
  const data = useLoaderData<typeof loader>()
  const [params, setParams] = useSearchParams()
  const navigation = useNavigation()
  const { revalidate } = useRevalidator()
  const [query, setQuery] = useState(data.q)
  // The q this page last put in the URL.
  const pushed = useRef(data.q)
  const shown = useRef(data)
  shown.current = data
  // The loader gives the first page; "more" pages are added here until the next load.
  const [loaded, setLoaded] = useState(data)
  const [items, setItems] = useState(data.items)
  const [total, setTotal] = useState(data.total)
  if (loaded !== data) {
    setLoaded(data)
    setItems(data.items)
    setTotal(data.total)
    // A URL change from elsewhere (nav link, back) wins over the search box.
    if (data.q !== pushed.current) {
      pushed.current = data.q
      setQuery(data.q)
    }
  }
  const [more, setMore] = useState<'idle' | 'loading' | string>('idle')
  const [uploads, setUploads] = useState<Upload[]>([])
  const [status, setStatus] = useState('')
  const [dragging, setDragging] = useState(false)
  const picker = useRef<HTMLInputElement>(null)
  const queue = useRef<Upload[]>([])
  const nextKey = useRef(0)
  const stop = useRef<AbortController>(null)

  // Leaving the page stops the upload in flight and drops the rest of the queue.
  useEffect(() => {
    const controller = new AbortController()
    stop.current = controller
    return () => {
      queue.current.length = 0
      controller.abort()
    }
  }, [])

  // Debounced search: the URL keeps the query, so reload and back keep it too.
  useEffect(() => {
    if (query === (params.get('q') ?? '')) return
    const timer = window.setTimeout(() => {
      pushed.current = query
      setParams((current) => {
        const next = new URLSearchParams(current)
        if (query) next.set('q', query)
        else next.delete('q')
        return next
      }, { replace: true, preventScrollReset: true })
    }, 250)
    return () => window.clearTimeout(timer)
  }, [query, params, setParams])

  async function loadMore() {
    setMore('loading')
    try {
      const page = await list(data.q, items.length)
      if (shown.current !== data) return setMore('idle')
      setItems((current) => [...current, ...page.items.filter((item) => !current.some(({ id }) => id === item.id))])
      setTotal(page.total)
      setMore('idle')
    } catch (error) {
      setMore(error instanceof TypeError ? 'cannot reach the artifacts service. check the connection and try again.' : (error as Error).message)
    }
  }

  function update(key: number, change: Partial<Upload>) {
    setUploads((current) => current.map((upload) => (upload.key === key ? { ...upload, ...change } : upload)))
  }

  async function upload(files: File[]) {
    if (!files.length) return
    const batch: Upload[] = files.map((file) => ({
      key: nextKey.current++, file,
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
      const { key, file } = queue.current[0]
      update(key, { state: 'uploading' })
      setStatus(`uploading ${file.name}`)
      try {
        await send(file, (progress) => update(key, { progress }), signal)
        setUploads((current) => current.filter((upload) => upload.key !== key))
        done++
      } catch (error) {
        update(key, { state: 'error', error: (error as Error).message })
      }
      queue.current.shift()
    }
    if (signal.aborted) return
    setStatus(done ? `uploaded ${done} file${done === 1 ? '' : 's'}.` : '')
    if (done) void revalidate()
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

  // A deleted file leaves the list; the selection moves to the next row, or the previous at the end.
  function removed(id: string) {
    const index = items.findIndex((item) => item.id === id)
    const next = items[index + 1] ?? items[index - 1]
    if (index >= 0) {
      setItems(items.filter((item) => item.id !== id))
      setTotal(total - 1)
    }
    setParams((current) => {
      const params = new URLSearchParams(current)
      if (index >= 0 && next) params.set('id', next.id)
      else params.delete('id')
      return params
    }, { replace: true, preventScrollReset: true })
  }

  const searching = navigation.state === 'loading' && navigation.location.pathname === '/artifacts'
  const errors = uploads.filter(({ state }) => state === 'error')

  return (
    <main className="artifacts">
      <title>artifacts · neenmachine</title>
      <div className="page-heading">
        <h1>artifacts</h1>
        <p className="muted">files on this machine. upload with the button, or drop files on the page.</p>
        <Curl>curl -F file=@<var>path</var> {shellQuote(`${window.location.origin}${api}/files`)}</Curl>
      </div>

      <div className="artifact-tools">
        <input
          type="search" aria-label="search by name" placeholder="search by name" value={query}
          onChange={(event) => setQuery(event.target.value)} autoComplete="off" spellCheck={false}
        />
        <button type="button" onClick={() => picker.current?.click()}>upload</button>
        <input ref={picker} type="file" multiple hidden onChange={(event) => {
          void upload([...(event.target.files ?? [])])
          event.target.value = ''
        }} />
      </div>

      {/* Sticky, so progress and errors stay in view while the list is scrolled. */}
      <div className="upload-panel">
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
        <p className="muted upload-status" role="status">{status}</p>
        <div role="alert">
          {errors.length > 0 && (
            <ul className="upload-errors">
              {errors.map(({ key, file, error }) => <li key={key}><strong>{file.name}</strong> was not uploaded: {error}</li>)}
            </ul>
          )}
        </div>
      </div>

      <p className="summary" aria-live="polite">
        {searching ? 'searching…' : data.q ? `${total} match${total === 1 ? '' : 'es'} for “${data.q}”` : `${total} file${total === 1 ? '' : 's'}`}
      </p>
      {items.length === 0 ? (
        <p className="muted">{data.q ? 'no file names match. try a shorter search.' : 'no files yet. drop a file here or choose upload.'}</p>
      ) : (
        <ListDetail
          items={items}
          title={(item) => item.name}
          meta={(item) => (
            <p className="meta">
              <span>{item.kind === 'other' ? /\.(\w{1,8})$/.exec(item.name)?.[1].toLowerCase() ?? 'file' : item.kind}</span>
              <span>{size(item.size)}</span>
              <Ago iso={item.created_at} />
            </p>
          )}
          href={(item) => `/artifacts/${item.id}`}
          hint={<>choose a file to preview it here. <kbd>↑</kbd> <kbd>↓</kbd> or <kbd>j</kbd> <kbd>k</kbd> move, <kbd>enter</kbd> opens the full page.</>}
          panel={(id, item) => <Panel key={id} id={id} item={item} onDeleted={() => removed(id)} />}
        />
      )}
      {items.length < total && (
        <p className="more">
          <button type="button" className="text-action" onClick={() => void loadMore()} disabled={more === 'loading'}>
            {more === 'loading' ? 'loading…' : `show more (${total - items.length} left)`}
          </button>
          {more !== 'idle' && more !== 'loading' && <span role="alert"> {more}</span>}
        </p>
      )}

      {dragging && <div className="drop-target" aria-hidden="true">drop to upload</div>}
    </main>
  )
}

// The selected file: from the loaded rows, else fetched by id (a reload on a later page, or a shared link).
function Panel({ id, item, onDeleted }: { id: string; item?: Artifact; onDeleted: () => void }) {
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
      <h2 className="artifact-name">{artifact.name}</h2>
      <ArtifactView artifact={artifact} onDeleted={onDeleted}>
        <Link to={`/artifacts/${artifact.id}`} viewTransition>open full page</Link>
      </ArtifactView>
    </>
  )
}
