import { type InfiniteData, useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Button, type ChoiceOption, Combobox, Glyph, Note, StatusBadge } from '../ui'
import { type Crumb, type Listing, list, pageSize } from './artifactsApi'
import { failure } from './artifactCommands'
import { type FieldEvent, kept, key, type Results, shown, start, step } from './artifactSearch'
import { listingQuery } from './artifactsQuery'
import { type SourceKind } from './pagesApi'

const publishable = (name: string) => /\.(html?|zip)$/i.test(name)
const blank = [9, 10, 11, 12, 13, 32]
export const canPublish = ({ name }: { name: string }) => publishable(name)

export function PublicationFile({ file, previous, onFile, disabled }: {
  file?: File; previous: string; onFile: (file?: File) => void; disabled: boolean
}) {
  const input = useRef<HTMLInputElement>(null)
  const [error, setError] = useState('')
  async function choose(files: FileList | null) {
    if (!files?.length) return
    const [chosen] = files
    // A refused choice replaces the previous file, so only its own refusal shows.
    const refuse = (message: string) => { setError(message); onFile(undefined) }
    if (files.length !== 1 || !publishable(chosen.name)) return refuse('choose one HTML or ZIP file.')
    // A blank HTML file would publish a blank page; say so here, at the source. The rule is the server's and the CLI's:
    // under 64 KiB and only ASCII whitespace bytes.
    if (/\.html?$/i.test(chosen.name) && chosen.size < 65536 && new Uint8Array(await chosen.arrayBuffer()).every(byte => blank.includes(byte))) {
      return refuse(`${chosen.name} is empty. choose a file with content.`)
    }
    setError('')
    onFile(chosen)
  }
  return <>
    <input hidden ref={input} type="file" accept=".html,.htm,.zip" disabled={disabled} onChange={event => {
      const input = event.currentTarget
      void choose(input.files).finally(() => { input.value = '' })
    }} />
    <Button className="mb-[8px] w-full [&]:min-h-[64px] border border-line-strong" disabled={disabled} onClick={() => input.current?.click()}
      onDragOver={event => event.preventDefault()} onDrop={event => {
        event.preventDefault()
        if (!disabled) void choose(event.dataTransfer.files)
      }}><Glyph name="upload" />{file ? 'choose a different file' : 'choose an HTML or ZIP file'}</Button>
    {error && <Note tone="danger" role="alert" className="my-2">{error}</Note>}
    {file ? <p className="publication-file flex flex-wrap items-center gap-2 border border-code-line bg-code-bg px-3 py-2 text-code-fg" role="status"><Glyph name={/\.zip$/i.test(file.name) ? 'other' : 'html'} /><code className="min-w-0 wrap-anywhere">{file.name}</code><StatusBadge>selected</StatusBadge></p>
      : previous ? <p role="status">reselect {previous}. the draft saved its name, not the file.</p> : !error && <p className="text-muted">or drop one file on the choose button.</p>}
  </>
}

// `onSource` gets the draft's source, and whether the field names it (`ready`; an artifact search being edited does not).
export function PublicationSource({ kind, source, onSource }: {
  kind: SourceKind; source?: Crumb; onSource: (source?: Crumb, ready?: boolean) => void
}) {
  return kind === 'artifact' ? <ArtifactSearch source={source} onSource={onSource} /> : <FolderBrowser source={source} onSource={onSource} />
}


// Every HTML and ZIP file in artifacts, newest first; typing searches them all by name on the server. The field's state
// (text, chosen file, query and its results) lives in `artifactSearch`; this component renders it and sends it events.
function ArtifactSearch({ source, onSource }: { source?: Crumb; onSource: (source?: Crumb, ready?: boolean) => void }) {
  const client = useQueryClient()
  const cached = (q: string) => hitsOf(client.getQueryData<InfiniteData<Listing | null>>(publishableKey(q)))
  const [field, setField] = useState(() => start(source, cached))
  const current = useRef(field)
  const send = (event: FieldEvent) => {
    const before = current.current
    const after = current.current = step(before, event, cached)
    setField(after)
    const [was, now] = [kept(before), kept(after)]
    if (now.source !== was.source || now.ready !== was.ready) onSource(now.source && { id: now.source.id, name: now.source.name }, now.ready)
  }
  // A new query waits for typing to pause, unless its results are already loaded.
  const [requested, setRequested] = useState(field.query)
  useEffect(() => {
    if (cached(field.query)) return setRequested(field.query)
    const timer = setTimeout(() => setRequested(field.query), 200)
    return () => clearTimeout(timer)
  }, [field.query])
  const query = useInfiniteQuery({
    queryKey: publishableKey(requested), retry: false, initialPageParam: 0,
    queryFn: ({ pageParam, signal }) => list('', requested, true, pageParam, pageSize, signal, true),
    getNextPageParam: (last, pages) => last && pages.length * pageSize < last.total ? pages.length * pageSize : undefined,
  })
  const results = hitsOf(query.data)
  useEffect(() => { if (results) send({ type: 'results', query: requested, results }) }, [query.data])
  // A failure counts once its fetch ends: a query that failed before shows `searching…` while it is fetched again.
  useEffect(() => {
    if (query.isError && !query.isFetching) send({ type: 'fail', query: requested, error: failure(query.error) })
    else if (query.isPaused && !query.data) send({ type: 'fail', query: requested, error: 'offline. reconnect to find files.' })
  }, [query.errorUpdatedAt, query.isPaused, query.isFetching])
  const view = shown(field)
  const failed = field.status === 'failed'
  // The hint shows the nearest folders; its title has the whole path.
  const options: ChoiceOption[] = view.hits.map(({ id, name, path }) => ({ value: id, label: name, hint: path && <span title={path}>{ltr(path)}</span> }))
  if (view.more) options.push({ value: more, action: true, label: query.isFetchingNextPage ? 'loading more…' : view.moreError ? 'retry show more' : 'show more', hint: view.moreError })
  if (failed) options.push({ value: retry, action: true, label: 'retry files', hint: field.error })
  // Show more adds rows where it was: the first new row comes into view (a file row is taller than the action row).
  const moreFrom = useRef<number>(undefined)
  useLayoutEffect(() => {
    if (moreFrom.current === undefined || view.hits.length <= moreFrom.current) return
    document.querySelectorAll('.publication-files [role=option]')[moreFrom.current]?.scrollIntoView({ block: 'nearest' })
    moreFrom.current = undefined
  }, [view.hits.length])
  function again() {
    send({ type: 'retry' })
    void query.refetch()
  }
  return <div className="publication-picker m-0 mb-[10px] [&_.actions:not(:empty)]:mb-[8px] [&_.choice-field]:mb-[10px] [&_.choice-field]:w-full" onBlur={event => {
    if (!event.currentTarget.contains(event.relatedTarget)) send({ type: 'blur' })
  }} onKeyDownCapture={event => {
    // The model decides what Enter and Escape do (`key`); an IME's keys are its own.
    const input = event.target
    if (event.nativeEvent.isComposing || !(input instanceof HTMLInputElement) || (event.key !== 'Enter' && event.key !== 'Escape')) return
    const outcome = key(current.current, event.key, !!input.getAttribute('aria-activedescendant'))
    if (outcome === 'none' || outcome === 'field') {
      event.preventDefault()
      event.stopPropagation()
    }
    // Base UI's input never sees this Escape (with its list closed and no value it would also let it close the dialog).
    if (outcome === 'field') send({ type: 'escape' })
  }} onInput={event => {
    // Base UI holds an IME's text until it commits; the field drops its choice as soon as the text changes.
    if ((event.nativeEvent as InputEvent).isComposing) send({ type: 'type', text: (event.target as HTMLInputElement).value })
  }}>
    {/* Results are paged (50 at a time), so a plain list stays light and keeps its place when show more adds rows. */}
    <Combobox label="artifact file" placeholder="search HTML and ZIP files…" popupClassName="publication-files [&_.choice-copy]:flex-col [&_.choice-copy]:items-stretch [&_.choice-copy]:gap-0 [&_.choice-hint]:[direction:rtl] [&_.choice-hint]:text-left" options={options} value={field.selected?.id ?? ''}
      virtualizeAfter={Infinity} enterKeyHint="search" empty={view.status} query={field.text} onQueryChange={(text, details) => {
        // Only typing edits the text; Base UI's own writes (on pick, close, Escape) are events of the model.
        if (details.reason === 'input-change') send({ type: 'type', text })
        // Base UI clears a closed field on Escape and stops the key while the field has a value; it belongs to the dialog.
        else if (details.reason === 'escape-key' && key(current.current, 'Escape') === 'pass') details.allowPropagation()
      }}
      onOpenChange={(open, { reason }) => send(open ? { type: 'open' } : reason === 'escape-key' ? { type: 'escape' } : { type: 'close', emptied: reason === 'input-clear' })}
      onValueChange={(id, details) => {
        if (id !== more && id !== retry) return send({ type: 'pick', id })
        details.cancel()
        if (id === retry) again()
        else if (!query.isFetchingNextPage) {
          moreFrom.current = view.hits.length
          void query.fetchNextPage()
        }
      }}
      onClear={field.selected && (() => send({ type: 'clear' }))} />
    {/* An open list shows the failure and its retry as a row, so it never covers them here. */}
    {failed ? !field.open && <><p role="alert" className="form-error m-0 text-(length:--text-2xs) text-danger empty:hidden">{field.error}</p><Button onMouseDown={event => event.preventDefault()} onClick={event => {
      // The field keeps focus and its query (a press does not blur it; a keyboard retry returns to it).
      event.currentTarget.parentElement?.querySelector('input')?.focus()
      again()
    }}>retry files</Button></>
      : <p className="text-muted" role="status">{view.status}</p>}
  </div>
}

const more = '\u0000more'
const retry = '\u0000retry'
const publishableKey = (q: string) => ['artifacts', 'publishable', q]
// The file rows' hints sit in a right-to-left box, which cuts a long folder path at its start. Isolated left to right,
// the text keeps its order (and a trailing bracket stays put).
const ltr = (text: string) => `\u2066${text}\u2069`
const hitsOf = (data?: InfiniteData<Listing | null>): Results | undefined => data && {
  total: data.pages.at(-1)?.total ?? 0,
  hits: data.pages.flatMap(page => page?.items ?? []).map(({ id, name, folder_path = [] }) => ({
    id, name, path: ['artifacts', ...folder_path.map(folder => folder.name)].join(' › ') })),
}

function FolderBrowser({ source, onSource }: { source?: Crumb; onSource: (source: Crumb) => void }) {
  const [folder, setFolder] = useState(source?.id ?? '')
  const query = useQuery(listingQuery(useQueryClient(), folder, '', false, 0, 1))
  const data = query.data
  const folders = (data?.folders ?? []).map(({ id, name }) => ({ value: id, label: name }))
  const path = [{ id: '', name: 'artifacts' }, ...data?.path ?? []]
  // One line at every width: a deep path keeps its two nearest folders after "…", which goes back to the top.
  const deep = path.length > 3
  const here = folder ? data?.path.at(-1) : undefined
  const chosen = !!here && source?.id === here.id
  return <div className="publication-picker m-0 mb-[10px] [&_.actions:not(:empty)]:mb-[8px] [&_.choice-field]:mb-[10px] [&_.choice-field]:w-full">
    {/* The open folder, when it is the chosen one, is named by its use button. */}
    {source && source.id !== folder && <p className="publication-file flex flex-wrap items-center gap-2 border border-code-line bg-code-bg px-3 py-2 text-code-fg" role="status"><code className="min-w-0 wrap-anywhere">{source.name}</code><StatusBadge>selected</StatusBadge></p>}
    <nav className="crumbs m-0 -ml-[6px] mb-[8px] [&_.crumb:last-child]:min-w-0 [&_:is(button,[aria-current])]:min-w-0 [&_:is(button,[aria-current])]:overflow-hidden [&_:is(button,[aria-current])]:text-ellipsis [&_button]:max-w-[10rem] [&_button]:rounded-control [&_button]:bg-transparent [&_button]:px-[6px] [&_button]:py-[2px] [&_button]:text-muted [&_button]:[font:inherit] [&_button]:cursor-pointer hover:[&_button:hover]:bg-hover hover:[&_button:hover]:text-fg pointer-coarse:[&_button]:min-h-(--spacing-target-coarse) pointer-coarse:[&_.dots>button]:box-border pointer-coarse:[&_.dots>button]:min-w-(--spacing-target-coarse) pointer-coarse:[&_.dots>button]:me-[-9px]" aria-label="folder">
      {deep && <span className="crumb dots"><button type="button" aria-label="artifacts" title={path.map(crumb => crumb.name).join(' › ')} onClick={() => setFolder('')}>…</button></span>}
      {(deep ? path.slice(-2) : path).map((crumb, at) => <span key={crumb.id} className="crumb">
        {(at > 0 || deep) && <Glyph name="chevron" />}
        {crumb === path.at(-1) ? <span aria-current="location"><bdi>{crumb.name}</bdi></span>
          : <button type="button" onClick={() => setFolder(crumb.id)}><bdi>{crumb.name}</bdi></button>}
      </span>)}
    </nav>
    {query.isError ? <><p role="alert" className="form-error m-0 text-(length:--text-2xs) text-danger empty:hidden">{failure(query.error)}</p><Button onClick={() => void query.refetch()}>retry sources</Button></>
      : query.isPending ? <p role="status">{query.isPaused ? 'offline. reconnect to browse sources.' : 'loading sources…'}</p>
      : data === null && <p role="status">this folder no longer exists.</p>}
    {here && <div className="actions flex flex-wrap items-center gap-1.5">
      <Button aria-pressed={chosen} onClick={() => onSource(here)}>{chosen ? 'using this folder' : 'use this folder'}</Button>
    </div>}
    {!!folders.length && <Combobox label="browse folders" value="" options={folders} onValueChange={setFolder} />}
    {data && !folder && !folders.length && <p className="text-muted">no folders yet.</p>}
  </div>
}
