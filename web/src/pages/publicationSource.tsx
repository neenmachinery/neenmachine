import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useRef, useState } from 'react'
import { Combobox, Glyph } from '../ui'
import { type Crumb, pageSize } from './artifactsApi'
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
  kind: SourceKind; source?: Crumb; onSource: (source: Crumb) => void
}) {
  const [folder, setFolder] = useState(kind === 'folder' ? source?.id ?? '' : '')
  const [offset, setOffset] = useState(0)
  const query = useQuery(listingQuery(useQueryClient(), folder, '', false, offset, kind === 'folder' ? 1 : undefined))
  const data = query.data
  function browse(id: string, at = 0) { setFolder(id); setOffset(at) }
  const options = (data?.items ?? []).filter(canPublish).map(({ id, name }) => ({ value: id, label: name }))
  const folders = (data?.folders ?? []).map(({ id, name }) => ({ value: id, label: name }))
  return <div className="publication-picker">
    {/* The open folder, when it is the chosen one, is named once: by its crumb. */}
    {source && !(kind === 'folder' && source.id === folder) && <p className="publication-file" role="status"><strong>{source.name}</strong><span className="muted">selected</span></p>}
    {/* Where the picker is; each folder above the current one opens it. */}
    <nav className="crumbs publication-path" aria-label="folder">
      {[{ id: '', name: 'artifacts' }, ...data?.path ?? []].map((crumb, at, path) => <span key={crumb.id} className="crumb">
        {at > 0 && <Glyph name="chevron" />}
        {at === path.length - 1 ? <span aria-current="location"><bdi>{crumb.name}</bdi>{at > 0 && kind === 'folder' && source?.id === crumb.id && <span className="muted"> · selected</span>}</span>
          : <button type="button" onClick={() => browse(crumb.id)}><bdi>{crumb.name}</bdi></button>}
      </span>)}
    </nav>
    {query.isError ? <><p role="alert" className="form-error">{failure(query.error)}</p><button type="button" className="button" onClick={() => void query.refetch()}>retry sources</button></>
      : query.isPending ? <p role="status">{query.isPaused ? 'offline. reconnect to browse sources.' : 'loading sources…'}</p>
      : data === null && <p role="status">this folder no longer exists.</p>}
    <div className="actions">
      {kind === 'folder' && folder && data && <button type="button" className="button" onClick={() => onSource(data.path.at(-1)!)}>use this folder</button>}
    </div>
    {!!folders.length && <Combobox label="browse folders" value="" options={folders} onValueChange={id => browse(id)} />}
    {kind === 'artifact' && data && <>
      {options.length ? <Combobox label="artifact file" options={options} value={source?.id ?? ''} onValueChange={id => onSource({ id, name: options.find(option => option.value === id)!.label })} />
        : <p className="muted">no HTML or ZIP files in this batch.</p>}
      <div className="actions">
        {offset > 0 && <button type="button" className="button" onClick={() => browse(folder, offset - pageSize)}>previous files</button>}
        {offset + data.items.length < data.total && <button type="button" className="button" onClick={() => browse(folder, offset + pageSize)}>next files</button>}
      </div>
    </>}
    {kind === 'folder' && data && !folder && !folders.length && <p className="muted">no folders yet.</p>}
  </div>
}
