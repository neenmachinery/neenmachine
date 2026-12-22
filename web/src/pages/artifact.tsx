import { useAgentContextRef } from '../AgentContextRef'
import { SkeletonPage } from '../Skeleton'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { artifactQuery, listingQuery, moveToTrash, refreshListings, useArtifactChange, useArtifactsOnline } from './artifactsQuery'
import { type ReactNode, useEffect, useRef, useState } from 'react'
import { replace, type LoaderFunctionArgs, useNavigate, useParams } from 'react-router'
import { ArtifactMeta, Preview } from '../ArtifactPreview'
import { Dialog } from '../Dialog'
import { notice } from '../notice'
import { IconButton, Button, Glyph, ignoreHotkey, listStep, Menu } from '../ui'
import { ArtifactRouteError, Crumbs, Curl, artifactShell } from './artifacts'
import { failure, shellQuote } from './artifactCommands'
import { Publication, canPublish } from './pagePublication'
import { type Artifact, type Crumb, folderUrl, kindLabel, selectIn, trashUrl } from './artifactsApi'

// `trash` is not a file id. Keep the query-based view as the single URL owner.
export function loader({ params, request }: LoaderFunctionArgs) {
  if (params.id !== 'trash') return null
  const target = new URL(trashUrl, request.url)
  const source = new URL(request.url)
  for (const key of ['q', 'id']) {
    const value = source.searchParams.get(key)
    if (value) target.searchParams.set(key, value)
  }
  return replace(target.pathname + target.search)
}

export function Component() {
  const client = useQueryClient()
  const { id = '' } = useParams()
  const query = useQuery(artifactQuery(client, id))
  const folder = useQuery({ ...listingQuery(client, query.data?.folder_id ?? '', '', false, 0, 1), enabled: !!query.data?.folder_id })
  const artifact = query.data
  const path = artifact?.folder_path ?? (artifact?.folder_id ? folder.data?.path ?? [] : [])
  const navigate = useNavigate()
  useEffect(() => { if (artifact === null) void refreshListings(client) }, [artifact, client])
  // The files in this file's folder, fetched once per file on the first j/k or delete.
  // shortcut: only the folder's first 200 files (the API page limit); page through them if folders grow past that.
  const loadSiblings = (folder: string | null | undefined) =>
    client.fetchQuery(listingQuery(client, folder ?? '', '', false, 0, 200)).then(({ shown }) => shown.value?.items ?? [])

  // Escape goes back to the file's folder with the file selected; j/k open the next or previous file there.
  useEffect(() => {
    if (!artifact) return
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
      }, () => notice.error('cannot reach the artifacts service.'))
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [artifact, navigate])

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

  if (query.isPending) return <SkeletonPage name="artifacts" shape="list-detail" />
  if (!artifact) return <ArtifactRouteError
    message={query.isError ? failure(query.error) : 'this file does not exist. it was deleted, or the link is wrong.'}
    retry={query.isError ? () => void query.refetch() : undefined} />

  return (
    <main className={artifactShell}>
      <title>{`${artifact.name} · neenmachine`}</title>
      <header className="content-header box-border flex shrink-0 items-center justify-between gap-4 px-gutter py-1.5">
        <nav aria-label="path" className="flex min-w-0 flex-1 items-center"><Crumbs path={path} current={artifact.name} /></nav>
      </header>
      <article className="artifact-page box-border w-full min-w-0 px-[28px] pt-3 pb-[48px] [@media(max-width:700px)]:px-4 [@media(max-width:700px)]:pt-2 [@media(max-width:700px)]:pb-4">
        <h1 data-landing tabIndex={-1} className="artifact-name wrap-anywhere m-[0_0_.35rem] text-lg tracking-[-.01em]">{artifact.name}</h1>
        <p className="mt-0 mb-2 text-(length:--text-2xs) text-muted">{kindLabel(artifact)}</p>
        <ArtifactView key={artifact.id} artifact={artifact}
          onTrashed={() => {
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

// The undo action can outlive the menu and route that created it.
export function useMoveFile() {
  const client = useQueryClient()
  const { mutateAsync } = useArtifactChange()
  return (artifact: Artifact, folder: string | null, to: string, path: Crumb[], undoable = true) => {
    const id = `artifact:${artifact.id}:move`
    const write = (from: Artifact, target: string | null, crumbs?: Crumb[]) => mutateAsync({ entity: { file: from, kind: 'file' }, folder: target, path: crumbs })
    const run = () => write(artifact, folder, path).then((result) => {
      if (!undoable || !('folder_id' in result) || result.folder_id !== folder ||
          client.getQueryData(artifactQuery(client, artifact.id).queryKey)?.shown.value?.folder_id !== folder) return
      notice.undo(`moved ${artifact.name} to ${to}.`, { id, duration: 6000, undo: () => {
        const undo = () => void client.fetchQuery(artifactQuery(client, artifact.id)).then(({ shown }) => {
          if (shown.value?.folder_id !== folder) throw new Error('this file moved again. check its current folder before moving it.')
          return write(shown.value, artifact.folder_id, artifact.folder_path)
        }).catch((error) => {
          notice.error(failure(error), { id, action: { label: 'retry', run: undo } })
        })
        undo()
      } })
    })
    return run()
  }
}

export function FolderPicker({ start, run, unavailable, errorRow = true }: {
  start: string; run: (at: string, name: string, path: Crumb[]) => Promise<void>; unavailable?: (at: string) => boolean
  // false when run never throws (it reports its own failures), so no empty error row is kept.
  errorRow?: boolean
}) {
  const [at, setAt] = useState(start)
  const online = useArtifactsOnline()
  const picker = useRef<HTMLDivElement>(null)
  const query = useQuery(listingQuery(useQueryClient(), at, '', false, 0, 1))
  const listing = query.data ?? (query.isError ? { error: failure(query.error) } : query.data === null ? { error: 'this folder was deleted.' } : undefined)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const loaded = listing && !('error' in listing)
  const path = loaded ? listing.path : []
  const name = path.at(-1)?.name ?? 'artifacts'

  // Each folder shown takes focus at its first entry, so the keys keep their place while browsing.
  useEffect(() => {
    if (!query.data) return
    const first = ['.picker-list button', '.picker-head button', '.button.primary:not(:disabled)'].map((selector) => picker.current?.querySelector<HTMLElement>(selector))
    first.find(Boolean)?.focus()
  }, [at, query.isSuccess])
  const here = unavailable?.(at)
  async function move() {
    setBusy(true)
    setError('')
    try {
      await run(at, name, path)
    } catch (error) {
      setError(failure(error))
      setBusy(false)
    }
  }

  return (
    <div ref={picker} className="picker grid gap-[6px] data-[error-row]:[&>.form-error]:block data-[error-row]:[&>.form-error]:min-h-[18px] data-[error-row]:[&>.form-error]:m-0 data-[error-row]:[&>.form-error]:leading-[18px]" data-error-row={errorRow ? '' : undefined}>
      <p className="picker-head flex items-center gap-[6px] min-h-[28px] m-0 pb-[6px] border-b border-line-soft text-muted [&>.glyph]:mx-[6px]">
        {at ? <IconButton aria-label="up one folder" title="up one folder" disabled={busy}
          onClick={() => setAt(path.at(-2)?.id ?? '')}><Glyph name="up" /></IconButton> : <Glyph name="folder" />}
        <span className="menu-label">{at ? path.map(({ name }) => name).join(' / ') || '…' : 'artifacts'}</span>
      </p>
      {!listing ? <p className="text-muted picker-note py-[6px] px-[2px]" role="status">loading…</p>
        : 'error' in listing ? <p className="form-error m-0 text-(length:--text-2xs) text-danger empty:hidden" role="alert">{listing.error}</p>
        : listing.folders.length === 0 ? <p className="text-muted picker-note py-[6px] px-[2px]">no folders inside.</p>
        : <ul className="picker-list max-h-[15rem] m-0 p-0 overflow-auto list-none" onKeyDown={(event) => {
          // ↓ ↑ Home End move between the folders, as in a menu.
          const buttons = [...event.currentTarget.querySelectorAll('button')]
          const next = !event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey && listStep(event.key, buttons.indexOf(event.target as HTMLButtonElement), buttons.length)
          if (typeof next !== 'number') return
          event.preventDefault()
          buttons[next].focus()
        }}>{listing.folders.map((folder) => <li key={folder.id}>
          <Button className="w-full wrap-anywhere text-start [&]:justify-start [&]:px-2 [&_.menu-label]:min-w-0 [&_.menu-label]:flex-1 focus-visible:-outline-offset-2 [&_.glyph:last-child]:w-3 [&_.glyph:last-child]:text-muted" disabled={busy} onClick={() => setAt(folder.id)}><Glyph name="folder" /><span className="menu-label">{folder.name}</span><Glyph name="chevron" /></Button>
        </li>)}</ul>}
      <p className="form-error m-0 text-(length:--text-2xs) text-danger empty:hidden" role="alert">{error}</p>
      {here && loaded && !busy && !error ? <p className="text-muted picker-note py-[6px] px-[2px]">already in {name}</p> : (
        <Button className="primary" busy={busy} disabled={!loaded || !online} onClick={() => void move()}>
          {busy ? 'moving…' : `move to ${name}`}
        </Button>
      )}
    </div>
  )
}

// Use the same commands for the preview panel and full-page detail.
export function ArtifactView({ artifact, onTrashed, children }: {
  artifact: Artifact; onTrashed: () => void; children?: ReactNode
}) {
  useAgentContextRef('artifact', artifact.id, artifact.name)
  const [command, setCommand] = useState<'move' | 'publish'>()
  const [trashing, setTrashing] = useState(false)
  const [moving, setMoving] = useState(false)
  const client = useQueryClient()
  const navigate = useNavigate()
  const online = useArtifactsOnline()
  const move = useMoveFile()
  const trash = () => {
    if (!online || trashing) return
    setTrashing(true)
    moveToTrash(client, 'file', artifact, (url) => void navigate(url), onTrashed).catch(() => setTrashing(false))
  }
  const close = () => setCommand(undefined)
  const download = `curl -o ${shellQuote(artifact.name)} ${shellQuote(`${window.location.origin}${artifact.download_url}`)}`

  return <>
    <ArtifactMeta artifact={artifact} />
    {!online && <p className="text-muted" role="status">offline · changes are unavailable.</p>}
    <div className="artifact-actions -ml-[10px] mt-4 mb-0 mr-0 flex flex-wrap items-center gap-[6px] [@media(max-width:700px)]:[&>.button]:min-h-[var(--spacing-target-coarse)]">
      <Menu label="file actions" trigger={<Button title="file actions"><Glyph name="more" /><span className="label">file actions</span></Button>}>
        <a href={artifact.download_url} download={artifact.name}>download</a>
        {canPublish(artifact) && <button type="button" disabled={!online} onClick={() => setCommand('publish')}>publish page</button>}
        <button type="button" disabled={!online} onClick={() => setCommand('move')}>move to folder</button>
        <button type="button" disabled={!online || trashing} onClick={trash}>move to trash</button>
      </Menu>
      {children}
    </div>
    {command === 'publish' && <Publication command={{ action: 'publish', kind: 'artifact', source: artifact }} onClose={close} />}
    {command === 'move' && <Dialog open title={`move ${artifact.name}`} busy={moving} onOpenChange={close}>
      {(cancel, complete) => <><FolderPicker start={artifact.folder_id ?? ''} unavailable={(at) => at === (artifact.folder_id ?? '')}
        run={async (at, name, path) => {
          setMoving(true)
          try { await move(artifact, at || null, name, path); complete(close) } finally { setMoving(false) }
        }} />{cancel}</>}
    </Dialog>}
    <Curl copy={download}>{download}</Curl>
    <div className="preview mt-[20px]"><Preview artifact={artifact} /></div>
  </>
}
