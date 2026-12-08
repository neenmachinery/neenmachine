import { keepPreviousData, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'
import { type ChoiceOption, Combobox, Glyph } from '../ui'
import { type Crumb, type Listing, list, pageSize } from './artifactsApi'
import { failure } from './artifactCommands'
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
    <button type="button" className="button publication-drop" disabled={disabled} onClick={() => input.current?.click()}
      onDragOver={event => event.preventDefault()} onDrop={event => {
        event.preventDefault()
        if (!disabled) void choose(event.dataTransfer.files)
      }}><Glyph name="upload" />{file ? 'choose a different file' : 'choose an HTML or ZIP file'}</button>
    {error && <p className="form-error" role="alert">{error}</p>}
    {file ? <p className="publication-file" role="status"><Glyph name={/\.zip$/i.test(file.name) ? 'other' : 'html'} /><strong>{file.name}</strong><span className="muted">selected</span></p>
      : previous ? <p role="status">reselect {previous}. the draft saved its name, not the file.</p> : !error && <p className="muted">or drop one file on the choose button.</p>}
  </>
}

export function PublicationSource({ kind, source, onSource }: {
  kind: SourceKind; source?: Crumb; onSource: (source?: Crumb) => void
}) {
  return kind === 'artifact' ? <ArtifactSearch source={source} onSource={onSource} /> : <FolderBrowser source={source} onSource={onSource} />
}


// Every HTML and ZIP file in artifacts, newest first; typing searches them all by name on the server.
// Select-like: out of editing, the field names the chosen file, which stays among the options (checked).
function ArtifactSearch({ source, onSource }: { source?: Crumb; onSource: (source?: Crumb) => void }) {
  const [text, setText] = useState(source?.name ?? '')
  // The field showing the chosen name lists the newest files, not only that one.
  const search = text === source?.name ? '' : text.trim()
  const [q, setQ] = useState(search)
  useEffect(() => {
    const timer = setTimeout(() => setQ(search), 200)
    return () => clearTimeout(timer)
  }, [search])
  const query = useQuery({
    queryKey: ['artifacts', 'publishable', q], placeholderData: keepPreviousData, retry: false,
    queryFn: ({ signal }) => list('', q, true, 0, pageSize, signal, true),
  })
  const data = query.data
  // Results belong to their query: until the field's own results arrive there is nothing to pick, so Enter has no stale target.
  const fresh = !!data && q === search && !query.isPlaceholderData
  const [picked, setPicked] = useState<ChoiceOption>()
  const options: ChoiceOption[] = fresh ? data.items.map(({ id, name, folder_path = [] }) => ({ value: id, label: name,
    // Isolated left to right: the right-to-left box cuts the path at its start without moving a trailing bracket.
    hint: `\u2066${['artifacts', ...folder_path.map(folder => folder.name)].join(' › ')}\u2069` })) : []
  if (fresh && source && !options.some(option => option.value === source.id)) {
    options.push(picked?.value === source.id ? picked : { value: source.id, label: source.name })
  }
  // Leaving the field without a pick names the chosen file again (or nothing). Base UI's own clear on close is ignored:
  // Enter with nothing to pick keeps the typed query, and so does the retry button.
  return <div className="publication-picker" onBlur={event => {
    if (!event.currentTarget.contains(event.relatedTarget)) setText(source?.name ?? '')
  }} onKeyDownCapture={event => {
    // Enter while searching neither picks nor submits, and the typed query keeps its highlight request for its results.
    if (event.key === 'Enter' && !fresh && event.target instanceof HTMLInputElement) { event.preventDefault(); event.stopPropagation() }
  }}>
    <Combobox label="artifact file" placeholder="search HTML and ZIP files…" popupClassName="publication-files" options={options} value={source?.id ?? ''}
      empty={fresh ? undefined : 'searching…'} query={text} onQueryChange={(next, { reason }) => { if (reason !== 'input-clear') setText(next) }}
      onValueChange={id => {
        const option = options.find(option => option.value === id)!
        setPicked(option)
        onSource({ id, name: option.label })
      }}
      onClear={source && (() => { setText(''); onSource(undefined) })} />
    {query.isError ? <><p role="alert" className="form-error">{failure(query.error)}</p><button type="button" className="button" onMouseDown={event => event.preventDefault()} onClick={event => {
      // The field keeps focus and its query (a press does not blur it; a keyboard retry returns to it), so leaving it
      // later names the chosen file again.
      event.currentTarget.parentElement?.querySelector('input')?.focus()
      void query.refetch()
    }}>retry files</button></>
      : <p className="muted" role="status">{fileStatus(query, q, fresh)}</p>}
  </div>
}

function fileStatus({ data, isPaused }: { data?: Listing | null; isPaused: boolean }, q: string, fresh: boolean) {
  if (!data) return isPaused ? 'offline. reconnect to find files.' : 'loading files…'
  if (!fresh) return 'searching…'
  const shown = data.items.length
  if (!data.total) return q ? `no HTML or ZIP files match “${q}”.` : 'no HTML or ZIP files in artifacts yet.'
  if (data.total > shown) return `${q ? 'first' : 'newest'} ${shown} of ${data.total}. type a name to narrow.`
  return `${data.total} ${data.total === 1 ? 'file' : 'files'}${q ? ' match' : ''}.`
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
  return <div className="publication-picker">
    {/* The open folder, when it is the chosen one, is named by its use button. */}
    {source && source.id !== folder && <p className="publication-file" role="status"><strong>{source.name}</strong><span className="muted">selected</span></p>}
    <nav className="crumbs publication-path" aria-label="folder">
      {deep && <span className="crumb dots"><button type="button" aria-label="artifacts" title={path.map(crumb => crumb.name).join(' › ')} onClick={() => setFolder('')}>…</button></span>}
      {(deep ? path.slice(-2) : path).map((crumb, at) => <span key={crumb.id} className="crumb">
        {(at > 0 || deep) && <Glyph name="chevron" />}
        {crumb === path.at(-1) ? <span aria-current="location"><bdi>{crumb.name}</bdi></span>
          : <button type="button" onClick={() => setFolder(crumb.id)}><bdi>{crumb.name}</bdi></button>}
      </span>)}
    </nav>
    {query.isError ? <><p role="alert" className="form-error">{failure(query.error)}</p><button type="button" className="button" onClick={() => void query.refetch()}>retry sources</button></>
      : query.isPending ? <p role="status">{query.isPaused ? 'offline. reconnect to browse sources.' : 'loading sources…'}</p>
      : data === null && <p role="status">this folder no longer exists.</p>}
    {here && <div className="actions">
      <button type="button" className="button toggle" aria-pressed={chosen} onClick={() => onSource(here)}>{chosen ? 'using this folder' : 'use this folder'}</button>
    </div>}
    {!!folders.length && <Combobox label="browse folders" value="" options={folders} onValueChange={setFolder} />}
    {data && !folder && !folders.length && <p className="muted">no folders yet.</p>}
  </div>
}
