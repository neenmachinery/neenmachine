import { keepPreviousData, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'
import { Combobox, Glyph } from '../ui'
import { type Crumb, list, pageSize } from './artifactsApi'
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
    {file ? <p className="publication-file" role="status"><Glyph name="html" /><strong>{file.name}</strong><span className="muted">selected</span></p>
      : previous ? <p role="status">reselect {previous}. the draft saved its name, not the file.</p> : !error && <p className="muted">or drop one file on the choose button.</p>}
  </>
}

export function PublicationSource({ kind, source, onSource }: {
  kind: SourceKind; source?: Crumb; onSource: (source: Crumb) => void
}) {
  return kind === 'artifact' ? <ArtifactSearch source={source} onSource={onSource} /> : <FolderBrowser source={source} onSource={onSource} />
}

// A folder path in one short line: the two nearest folders after "…" when it is deeper.
const short = (names: string[]) => (names.length > 3 ? ['…', ...names.slice(-2)] : names).join(' › ')

// Every HTML and ZIP file in artifacts, newest first; typing searches them all by name on the server.
function ArtifactSearch({ source, onSource }: { source?: Crumb; onSource: (source: Crumb) => void }) {
  const [text, setText] = useState(source?.name ?? '')
  const [q, setQ] = useState(text)
  useEffect(() => {
    const timer = setTimeout(() => setQ(text.trim()), 200)
    return () => clearTimeout(timer)
  }, [text])
  const query = useQuery({
    queryKey: ['artifacts', 'publishable', q], placeholderData: keepPreviousData, retry: false,
    queryFn: ({ signal }) => list('', q, true, 0, pageSize, signal, true),
  })
  const data = query.data
  const options = (data?.items ?? []).map(({ id, name, folder_path = [] }) => ({ value: id, label: name, hint: short(['artifacts', ...folder_path.map(folder => folder.name)]) }))
  return <div className="publication-picker">
    <Combobox label="artifact file" placeholder="search HTML and ZIP files…" options={options} value={source?.id ?? ''} query={text} onQueryChange={setText}
      onValueChange={id => onSource({ id, name: options.find(option => option.value === id)!.label })} />
    {query.isError ? <><p role="alert" className="form-error">{failure(query.error)}</p><button type="button" className="button" onClick={() => void query.refetch()}>retry files</button></>
      : <p className="muted" role="status">{!data ? query.isPaused ? 'offline. reconnect to find files.' : 'loading files…'
        : !data.total ? q ? `no HTML or ZIP files match “${q}”.` : 'no HTML or ZIP files in artifacts yet.'
        : data.total > options.length ? `${q ? 'first' : 'newest'} ${options.length} of ${data.total}. type a name to narrow.`
        : `${data.total} ${data.total === 1 ? 'file' : 'files'}${q ? ' match' : ''}.`}</p>}
  </div>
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
      {deep && <span className="crumb"><button type="button" aria-label="artifacts" title={path.map(crumb => crumb.name).join(' › ')} onClick={() => setFolder('')}>…</button></span>}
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
