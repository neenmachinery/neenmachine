import { SkeletonDetail, SkeletonPage } from '../Skeleton'
import { useQueries, useQuery, useQueryClient } from '@tanstack/react-query'
import { artifactQuery, listingQuery, refreshArtifacts, useArtifactChange } from './artifactsQuery'
import { Dialog, openDialog } from '../Dialog'
import { Publication, PublishSource } from './pagePublication'
import { CopyButton, errorText, failure, mutate, shellQuote, unreachable } from './artifactCommands'
import { type ReactNode, useCallback, useEffect, useEffectEvent, useId, useLayoutEffect, useRef, useState } from 'react'
import { Link, type LoaderFunctionArgs, type ShouldRevalidateFunctionArgs, matchPath, useLoaderData, useNavigate, useNavigation, useSearchParams } from 'react-router'
import { readJson } from '../api'
import { ListDetail } from '../ListDetail'
import { usePrefetchTextWorker } from '../textWorker'
import { size } from '../size'
import { Time } from '../Time'
import { notice } from '../notice'
import { shortcuts } from '../shortcuts'
import { CutStart, Glyph, Icon, ignoreHotkey, LegacyMenu as Menu, PageHeader, PageState, SearchField, useFinderColumns } from '../ui'
import { useUrlSearch } from '../useUrlSearch'
import { ArtifactHead, Where } from '../ArtifactPreview'
import { ArtifactView, useMoveFile } from './artifact'
import { Columns, type FolderCommand, fileRow, folderRow } from './artifactsColumns'
import { type Artifact, type Crumb, type Folder, api, folderUrl, isArtifact, kindLabel, pageSize, selectIn } from './artifactsApi'

type Upload = { key: number; file: File; folder: string; progress?: number; state: 'waiting' | 'uploading' | 'error'; error?: string }
export async function loader({ request }: LoaderFunctionArgs) {
  const params = new URL(request.url).searchParams
  const q = params.get('q') ?? ''
  const folder = params.get('folder') ?? ''
  const everywhere = q !== '' && params.get('everywhere') === '1'
  const limits = await fetch(`${api}/limits`, { signal: request.signal, cache: 'no-store' })
    .then((r) => readJson<{ max_bytes: number }>(r, (b) => typeof b?.max_bytes === 'number'))
  return { q, folder, everywhere, maxBytes: limits.max_bytes }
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

// Keep the current label's room first. Fold parents as a group when their full labels won't fit.
export function Crumbs({ path, current }: { path: Crumb[]; current?: ReactNode }) {
  const parents = current ? path : path.slice(0, -1)
  const hidden = path.length + (current ? 1 : 0) > 3 ? parents.slice(0, -1) : []
  const last = !current && path.at(-1)
  const up = parents.at(-1)
  const names = (crumbs: Crumb[]) => crumbs.map(({ name }) => name).join(' / ')
  const crumbs = useRef<HTMLSpanElement>(null)
  const group = useRef<HTMLSpanElement>(null)
  const leaf = useRef<HTMLSpanElement>(null)
  useLayoutEffect(() => {
    const row = crumbs.current!, above = group.current!, item = leaf.current
    if (!item) { row.removeAttribute('data-folded'); return }
    const label = item.querySelector<HTMLElement>('[aria-current]')!
    const fit = () => {
      const width = label.getBoundingClientRect().width
      const gap = parseFloat(getComputedStyle(row).columnGap)
      // The group stays measurable when folded; scrollWidth recovers the part of the leaf hidden by its ellipsis.
      const full = above.getBoundingClientRect().width + gap + item.getBoundingClientRect().width +
        Math.max(0, label.scrollWidth - label.clientWidth)
      row.toggleAttribute('data-folded', full > row.clientWidth || width === 0)
    }
    fit()
    const observer = new ResizeObserver(fit)
    observer.observe(row)
    observer.observe(above)
    return () => observer.disconnect()
  }, [path, current])
  return <span className="crumbs" ref={crumbs}>
    <span className="crumb-parents" ref={group}>
      <Link to="/artifacts" aria-current={!path.length && !current ? 'page' : undefined}>artifacts</Link>
      {hidden.length > 0 && <span className="crumb dots">
        <Glyph name="chevron" />
        <Link to={folderUrl(hidden.at(-1)!.id)} title={names(hidden)} aria-label={names(hidden)}>…</Link>
      </span>}
      {parents.slice(hidden.length).map(crumb => <span key={crumb.id} className="crumb">
        <Glyph name="chevron" />
        <Link to={folderUrl(crumb.id)}><bdi>{crumb.name}</bdi></Link>
      </span>)}
    </span>
    {(last || current) && <>
      <span className="crumb up dots"><Link to={folderUrl(up?.id)} title={['artifacts', ...parents.map(({ name }) => name)].join(' / ')}
        aria-label={`up to ${up?.name ?? 'artifacts'}`}>…</Link></span>
      <span className="crumb current" ref={leaf}>
        <Glyph name="chevron" />
        {last ? <Link to={folderUrl(last.id)} title={last.name} aria-current="page">{last.name}</Link>
          : <span aria-current="page" title={typeof current === 'string' ? current : undefined}>{current}</span>}
      </span>
    </>}
  </span>
}

export function Component() {
  const route = useLoaderData<typeof loader>()
  const client = useQueryClient()
  const prefetchItem = useCallback((id: string) => {
    if (!id.startsWith('folder-')) return client.prefetchQuery(artifactQuery(client, id))
  }, [client])
  const moveFile = useMoveFile()
  const [paging, setPaging] = useState({ route, count: 1 })
  if (paging.route !== route) setPaging({ route, count: 1 })
  const pages = useQueries({ queries: Array.from({ length: paging.route === route ? paging.count : 1 }, (_, index) =>
    listingQuery(client, route.folder, route.q, route.everywhere, index * pageSize)) })
  const first = pages[0]
  const data = { ...route, listing: first.data }
  const last = pages.at(-1)!
  const items = pages.flatMap(({ data }) => data?.items ?? [])
  const total = first.data?.total ?? 0
  const more = last.isPending || last.isFetching ? 'loading' : last.isError ? failure(last.error) : 'idle'
  const [params, setParams] = useSearchParams()
  const navigation = useNavigation()
  const navigate = useNavigate()
  const revalidate = () => refreshArtifacts(client)
  // The selected row may not be in the new results (folders are left out of a search).
  const [query, setQuery] = useUrlSearch({ drop: ['id'] })
  // The search scope, also without a search: clearing the box keeps it for the next one.
  const everywhere = params.get('everywhere') === '1'
  const searchBox = useRef<HTMLDivElement>(null)
  usePrefetchTextWorker()
  const showColumns = useFinderColumns(data.q)
  const selected = params.get('id')
  const fileDelete = useRef<HTMLButtonElement>(null)
  const [publishFolder, setPublishFolder] = useState<Crumb>()
  const [folderCommand, setFolderCommand] = useState<FolderCommand | null>(null)
  const focusRow = useRef<string | null>(params.get('id') ?? '')
  const latestFolder = useRef(route.folder)
  latestFolder.current = route.folder
  const previousFolder = useRef(route.folder)
  if (previousFolder.current !== route.folder) {
    previousFolder.current = route.folder
    focusRow.current = params.get('id') ?? ''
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
    if (focusRow.current === null) return
    const row = document.querySelector<HTMLElement>(focusRow.current ? `.list-column a[data-id="${CSS.escape(focusRow.current)}"]` : '.list-column')
    if (!row) return
    focusRow.current = null
    // Not on a fresh page load (a deep link: no ring before the user did anything), nor when the user has moved on to
    // another control; the panel's controls were replaced with the row's next file. Browsers without userActivation
    // (Safari < 16.4, Firefox < 120) focus as before.
    if (navigator.userActivation?.hasBeenActive === false) return
    if (document.activeElement === document.body || document.activeElement?.closest('.detail-panel')) row.focus()
  })

  // The page owns going up a folder, including when focus is in the preview.
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      const cmdUp = showColumns && shortcuts['finder columns'].parent.keys.includes(event.key) && event.metaKey
      if (!cmdUp && (showColumns || !shortcuts.artifacts.up.keys.includes(event.key))) return
      if (!data.folder || ignoreHotkey(event, cmdUp)) return
      if (cmdUp && (event.shiftKey || event.isComposing || event.keyCode === 229)) return
      // A view transition can change the URL before this page's listener unmounts.
      if (cmdUp && !matchPath('/artifacts', window.location.pathname)) return
      event.preventDefault()
      const parent = path.at(-2)?.id
      if (cmdUp) void navigate(folderUrl(parent), { preventScrollReset: true })
      else void navigate(selectIn(parent, `folder-${data.folder}`))
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  })

  function loadMore() {
    if (last.isError) void last.refetch()
    else setPaging({ route, count: pages.length + 1 })
  }

  function update(key: number, change: Partial<Upload>) {
    setUploads((current) => current.map((upload) => (upload.key === key ? { ...upload, ...change } : upload)))
  }

  async function upload(files: File[]) {
    if (!files.length) return
    // Files go to the folder shown when they were chosen, even if the page moves on before they are sent.
    const folder = latestFolder.current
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
    notice.success(`uploaded ${done} file${done === 1 ? '' : 's'}.`)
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

  const rows = [
    // The search matches file names only, so its results leave the folders out.
    ...(data.q ? [] : data.listing?.folders ?? []).map(folderRow),
    ...items.map(fileRow),
  ]

  // A deleted row leaves the list; the selection moves to the next row, or the previous at the end.
  function removed(id: string) {
    const index = rows.findIndex((row) => row.id === id)
    const next = rows[index + 1] ?? rows[index - 1]
    focusRow.current = index >= 0 && next ? next.id : null
    setParams((current) => {
      const params = new URLSearchParams(current)
      if (index >= 0 && next) params.set('id', next.id)
      else params.delete('id')
      return params
    }, { replace: true, preventScrollReset: true })
    void revalidate()
  }

  async function dragMove(file: Artifact, target: Folder) {
    const run = () => moveFile(file, target.id, target.name, [...(data.listing?.path.slice(0, data.listing.path.findIndex(({ id }) => id === target.parent_id) + 1) ?? []), target])
    try { await run() } catch (error) {
      const retry = () => void dragMove(file, target)
      notice.error(failure(error), { id: `artifact:${file.id}:move`, action: { label: 'retry', run: retry } })
    }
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

  const moreRows = items.length < total && (
    <p className="list-note">
      <button type="button" className="button ghost" onClick={() => void loadMore()} disabled={more === 'loading'}>
        {more === 'loading' ? 'loading…' : `show more (${total - items.length} left)`}
      </button>
      {more !== 'idle' && more !== 'loading' && <span role="alert"> {more}</span>}
    </p>
  )

  if (first.isError && first.data === undefined) throw first.error
  if (first.isPending) return <SkeletonPage name="artifacts" shape="finder" search={params.toString()} />
  if (!data.listing) {
    return <PageState title="folder not found" page="artifacts" header={<Crumbs path={[]} current="not found" />}
      message="this folder does not exist. it was deleted, or the link is wrong." action={<Link className="button" to="/artifacts">back to artifacts</Link>} />
  }

  return (
    <main className="artifacts" aria-busy={pending || undefined}>
      <title>{`${current ? current.name : 'artifacts'} · neenmachine`}</title>
      <PageHeader title={<>
        <Crumbs path={path} />
        {current && (
          // The key resets the menu when the folder changes: it must not stay open, mid-confirm, on the parent.
          <Menu key={current.id} label={`${current.name} folder actions`} icon="more">
            {(close) => <><button type="button" className="button publish-trigger" onClick={() => { close(); setPublishFolder(current) }}>publish folder</button>
              <FolderCommands empty={data.q ? undefined : !folderCount && !total} onCommand={(_, mode) => { close(); setFolderCommand({ folder: current, mode }) }} /></>}
          </Menu>
        )}
      </>}>
        <div ref={searchBox} className="artifact-search" role="search">
          {/* The scope control says where; the folder name would not fit the box on a phone. */}
          <SearchField value={query} onChange={setQuery} label={everywhere ? 'search all file names' : current ? 'search file names in this folder' : 'search top-level file names'}
            placeholder={everywhere ? 'search everywhere' : 'search files'} />
          <fieldset className="segmented">
            <legend className="sr-only">search in</legend>
            {[false, true].map((all) => (
              <label key={String(all)} title={all ? 'search every folder' : current ? 'search only this folder' : 'search only files not in a folder'}>
                <input type="radio" name="artifact-scope" checked={everywhere === all} onChange={() => setEverywhere(all)} />
                {all ? 'everywhere' : current ? 'this folder' : 'top level'}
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
            if (showColumns) void navigate(selectIn(data.folder, `folder-${folder.id}`), { preventScrollReset: true })
            else focusRow.current = `folder-${folder.id}`
            void revalidate()
          }} />}
        </Menu>
        <button type="button" className="button primary" aria-label="upload" title="upload" onClick={() => picker.current?.click()}>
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
      {showColumns ? (
        <Columns listing={data.listing} folder={data.folder} selected={selected} items={items} more={moreRows}
          onFolderCommand={setFolderCommand}
          onFileDelete={() => fileDelete.current?.click()} onMove={dragMove}
          preview={selected && !selected.startsWith('folder-') && (
            <Panel key={selected} id={selected} item={items.find(({ id }) => id === selected)} deleteTrigger={fileDelete}
              onDeleted={(name) => { notice.success(`deleted ${name}.`); removed(selected); void revalidate() }}
              onGone={() => void revalidate()} />
          )} />
      ) : rows.length === 0 && !selected ? (
        data.q ? (
          <div className="empty-state">
            <p>no file names match “{data.q}”{data.everywhere ? ' in any folder' : current ? ` in ${current.name}` : ' at the top level'}.</p>
            <span className="empty-actions">
              {!data.everywhere && <button type="button" className="button" onClick={() => { setEverywhere(true); focusSearch() }}>search everywhere</button>}
              <button type="button" className="button ghost" onClick={() => { setSearch((params) => params.delete('q')); focusSearch() }}>clear search</button>
            </span>
          </div>
        ) : (
          <div className="empty-state">
            <p>{current ? 'this folder is empty.' : 'no files yet.'} drop files here or upload them.</p>
            <span className="empty-actions">
              <button type="button" className="button" onClick={() => picker.current?.click()}><Glyph name="upload" />upload files</button>
            </span>
          </div>
        )
      ) : (
        <ListDetail
          items={rows}
          prefetchItem={prefetchItem}
          group={(row) => (row.folder ? 'folders' : data.q ? (data.everywhere ? 'matches everywhere' : 'matches') : 'files')}
          title={(row) => row.folder
            ? <><Glyph name="folder" /><span className="row-title">{row.folder.name}</span></>
            : <><Glyph name={row.file.kind} /><span className="row-text"><span className="row-title">{row.file.name}</span>
              {/* Where a narrow list has no room for the "where" column, the folder goes under the name. */}
              {data.everywhere && <CutStart className="row-where">{where(row.file)}</CutStart>}</span></>}
          meta={(row) => row.folder ? <>
            <span className="cell kind">folder</span><span className="cell size" /><When iso={row.folder.created_at} />
          </> : <>
            {/* Cut from the start, so the nearest folder stays in view. */}
            {data.everywhere && <CutStart className="cell where" title={where(row.file)}>{where(row.file)}</CutStart>}
            <span className="cell kind">{kindLabel(row.file)}</span>
            <span className="cell size">{size(row.file.size)}</span>
            <When iso={row.file.created_at} />
          </>}
          href={(row) => (row.folder ? folderUrl(row.folder.id) : `/artifacts/${row.file.id}`)}
          link={(row) => (row.folder ? folderUrl(row.folder.id) : null)}
          panel={(id, row) => id.startsWith('folder-')
            ? row?.folder
              ? <FolderPanel key={id} folder={row.folder} onDeleted={() => removed(id)} />
              : <p className="muted">folder not found. it was deleted, or the link is wrong.</p>
            : <Panel key={id} id={id} item={row?.file} onDeleted={(name) => { notice.success(`deleted ${name}.`); removed(id) }} onGone={() => void revalidate()} />}
        >
          {moreRows}
        </ListDetail>
      )}

      {folderCommand && <FolderCommandDialog key={folderCommand.folder.id} command={folderCommand}
        onClose={() => setFolderCommand(null)}
        onDeleted={() => {
          const { folder } = folderCommand
          notice.success(`deleted folder ${folder.name}.`)
          const index = path.findIndex(({ id }) => id === folder.id)
          if (index >= 0 || selected === `folder-${folder.id}`) {
            void navigate(folderUrl(index >= 0 ? path[index - 1]?.id : data.folder), { replace: true })
          } else void revalidate()
        }} />}
      {publishFolder && <Publication command={{ action: 'publish', kind: 'folder', source: publishFolder }} onClose={() => setPublishFolder(undefined)} />}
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
      <input id={id} className="input" name="name" aria-label={label} defaultValue={defaultValue} required maxLength={nameLimit}
        autoComplete="off" spellCheck={false} aria-invalid={invalid || undefined} aria-describedby={describedBy}
        onFocus={(event) => defaultValue && event.target.select()} onInput={(event) => setLength(event.currentTarget.value.length)} />
      {length >= nameLimit && <p className="muted name-limit" role="status">{nameLimit} characters is the limit.</p>}
    </>
  )
}

const renameDrafts = new Map<string, string>()

function FolderCommandDialog({ command: { folder, mode }, onClose, onDeleted }: {
  command: FolderCommand; onClose: () => void; onDeleted: () => void
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const rename = mode === 'rename'
  const change = useArtifactChange()
  const path = `/folders/${encodeURIComponent(folder.id)}`
  return <Dialog open title={`${rename ? 'rename' : 'delete'} ${folder.name}${rename ? '' : '?'}`}
    description={rename ? undefined : 'only an empty folder can be deleted. this cannot be undone.'}
    intent={rename ? 'default' : 'danger'} busy={busy} onOpenChange={() => { if (rename) renameDrafts.delete(folder.id); onClose() }}>
    {(cancel, complete) => <form onInput={(event) => {
      if (rename) renameDrafts.set(folder.id, String(new FormData(event.currentTarget).get('name') ?? ''))
    }} onSubmit={async (event) => {
      event.preventDefault()
      if (busy) return
      const name = String(new FormData(event.currentTarget).get('name') ?? '')
      setBusy(true)
      setError('')
      try {
        if (!rename) await mutate('DELETE', path)
        else if (name !== folder.name) {
          await change.mutateAsync({ entity: { kind: 'folder', ...folder }, name })
        }
        if (rename) renameDrafts.delete(folder.id)
        complete(rename ? () => {} : onDeleted)
      } catch (error) {
        setError(failure(error))
      } finally {
        setBusy(false)
      }
    }}>
      {rename && <fieldset disabled={busy}><NameInput label="folder name" defaultValue={renameDrafts.get(folder.id) ?? folder.name} invalid={!!error} /></fieldset>}
      {error && <p className="form-error" role="alert">{error}</p>}
      <div className="actions dialog-actions">
        {cancel}
        <button type="submit" className={`button ${rename ? 'primary' : 'danger'}`} disabled={busy}>
          {rename ? busy ? 'saving…' : 'save' : busy ? 'deleting…' : 'delete folder'}
        </button>
      </div>
    </form>}
  </Dialog>
}

function FolderCommands({ empty, onCommand }: {
  empty?: boolean; onCommand: (event: React.MouseEvent<HTMLButtonElement>, mode: FolderCommand['mode']) => void
}) {
  const hint = useId()
  return <div className="folder-actions">
    <div className="actions">
      <button type="button" className="button" aria-haspopup="dialog" onClick={(event) => onCommand(event, 'rename')}>rename</button>
      <button type="button" className="button" aria-haspopup="dialog" disabled={empty === false} aria-describedby={empty === false ? hint : undefined}
        onClick={(event) => onCommand(event, 'confirm')}>delete</button>
    </div>
    {empty === false && <p id={hint} className="muted hint">only an empty folder can be deleted.</p>}
  </div>
}

function FolderPanel({ folder, onDeleted }: { folder: Folder; onDeleted: () => void }) {
  const [command, setCommand] = useState<FolderCommand>()
  return (
    <>
      <p className="event-kind"><Glyph name="folder" />folder</p>
      <h2 className="artifact-name">{folder.name}</h2>
      <p className="meta"><span>created <Time iso={folder.created_at} /></span></p>
      <div className="artifact-actions"><Link className="button primary" to={folderUrl(folder.id)}>open folder</Link>
        <PublishSource kind="folder" source={folder} /></div>
      <FolderCommands onCommand={(event, mode) => openDialog(event, () => setCommand({ folder, mode }))} />
      {command && <FolderCommandDialog command={command} onClose={() => setCommand(undefined)}
        onDeleted={() => { notice.success(`deleted folder ${folder.name}.`); onDeleted() }} />}
      <p className="muted hint">only an empty folder can be deleted.</p>
    </>
  )
}

// The selected file: from the loaded rows, else fetched by id (a reload on a later page, or a shared link).
// A listed file found deleted (in another tab, with curl) refreshes the list and keeps its name and kind on show.
function Panel({ id, item, onDeleted, onGone, deleteTrigger }: {
  id: string; item?: Artifact; onDeleted: (name: string) => void; onGone: () => void; deleteTrigger?: { current: HTMLButtonElement | null }
}) {
  const query = useQuery(artifactQuery(useQueryClient(), id))
  const artifact = query.data === null ? 'missing' : query.data ?? item ?? (query.isError ? { error: failure(query.error) } : undefined)
  const [seen, setSeen] = useState(item)
  if (item && item !== seen) setSeen(item)
  const gone = artifact === 'missing' && item !== undefined
  const refresh = useEffectEvent(onGone)
  useEffect(() => { if (gone) refresh() }, [gone])
  if (!artifact) return <><span className="sr-only" role="status">loading file details…</span><SkeletonDetail /></>
  if (artifact === 'missing') {
    return seen ? <><ArtifactHead artifact={seen} /><p className="muted">this file was deleted.</p></> : <p className="muted">file not found. it was deleted, or the link is wrong.</p>
  }
  if ('error' in artifact) return <p className="alert" role="alert">{artifact.error}</p>
  return (
    <>
      <ArtifactHead artifact={artifact} />
      {(artifact.folder_path || artifact.folder_id !== item?.folder_id) && <Where artifact={artifact} />}
      <ArtifactView artifact={artifact} onDeleted={() => onDeleted(artifact.name)} deleteTrigger={deleteTrigger}>
        <Link className="button" to={`/artifacts/${artifact.id}`} viewTransition aria-label="full page" title="full page"><Icon name="page" />full page</Link>
      </ArtifactView>
    </>
  )
}
