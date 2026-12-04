import { SkeletonPage } from '../Skeleton'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { artifactQuery, listingQuery, refreshArtifacts, useArtifactChange } from './artifactsQuery'
import { type ReactNode, useEffect, useRef, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router'
import { ArtifactMeta, Preview } from '../ArtifactPreview'
import { notice } from '../notice'
import { Glyph, ignoreHotkey, LegacyMenu as Menu, PageHeader, PageState, underModal } from '../ui'
import { Crumbs, Curl } from './artifacts'
import { errorText, failure, shellQuote } from './artifactCommands'
import { PublishSource, canPublish } from './pagePublication'
import { type Artifact, type Crumb, folderUrl, kindLabel, list, selectIn } from './artifactsApi'

export function Component() {
  const client = useQueryClient()
  const { id = '' } = useParams()
  const query = useQuery(artifactQuery(client, id))
  const folder = useQuery({ ...listingQuery(client, query.data?.folder_id ?? '', '', false, 0, 1), enabled: !!query.data?.folder_id })
  const artifact = query.data
  const path = artifact?.folder_path ?? (artifact?.folder_id ? folder.data?.path ?? [] : [])
  const navigate = useNavigate()
  const heading = useRef<HTMLHeadingElement>(null)
  // The files in this file's folder, fetched once per file on the first j/k or delete.
  // shortcut: only the folder's first 200 files (the API page limit); page through them if folders grow past that.
  const siblings = useRef<Promise<Artifact[]>>(undefined)
  const loadSiblings = (folder: string | null | undefined) =>
    (siblings.current ??= list(folder ?? '', '', false, 0, 200).then((listing) => listing?.items ?? []))

  // A new file's page starts with focus on its name, not on the body.
  const readyId = artifact?.id
  useEffect(() => heading.current?.focus({ preventScroll: true }), [readyId])

  // Escape goes back to the file's folder with the file selected; j/k open the next or previous file there.
  useEffect(() => {
    if (!artifact) return
    siblings.current = undefined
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

  if (query.isError && artifact === undefined) throw query.error
  if (query.isPending) return <SkeletonPage name="artifacts" shape="list-detail" />
  if (!artifact) {
    return <PageState title="not found" page="artifacts" header={<Crumbs path={[]} current="not found" />}
      message="this file does not exist. it was deleted, or the link is wrong." action={<Link className="button" to="/artifacts">back to artifacts</Link>} />
  }

  return (
    <main className="artifacts">
      <title>{`${artifact.name} · neenmachine`}</title>
      <PageHeader title={<Crumbs path={path} current={artifact.name} />} />
      <article className="artifact-page">
        <p className="event-kind"><Glyph name={artifact.kind} />{kindLabel(artifact)}</p>
        <h2 ref={heading} tabIndex={-1} className="artifact-name">{artifact.name}</h2>
        <ArtifactView key={artifact.id} artifact={artifact}
          onDeleted={() => {
            void refreshArtifacts(client)
            notice.success(`deleted ${artifact.name}.`)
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
  return (artifact: Artifact, folder: string | null, to: string, path: Crumb[]) => {
    const id = `artifact:${artifact.id}:move`
    const write = (from: Artifact, target: string | null, crumbs?: Crumb[]) => mutateAsync({ entity: { file: from, kind: 'file' }, folder: target, path: crumbs })
    const run = () => write(artifact, folder, path).then((result) => {
      if (!('folder_id' in result) || result.folder_id !== folder ||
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

function MoveTo({ artifact }: { artifact: Artifact }) {
  return <Menu label="move to folder" icon="move" text="move to">
    {(close) => <FolderPicker artifact={artifact} close={close} />}
  </Menu>
}

function FolderPicker({ artifact, close }: { artifact: Artifact; close: () => void }) {
  const [at, setAt] = useState(artifact.folder_id ?? '')
  const picker = useRef<HTMLDivElement>(null)
  const query = useQuery(listingQuery(useQueryClient(), at, '', false, 0, 1))
  const listing = query.data ?? (query.isError ? { error: failure(query.error) } : query.data === null ? { error: 'this folder was deleted.' } : undefined)
  const moveFile = useMoveFile()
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
  const here = (artifact.folder_id ?? '') === at
  async function move() {
    setBusy(true)
    setError('')
    try {
      await moveFile(artifact, at || null, name, path)
      close()
    } catch (error) {
      setError(failure(error))
      setBusy(false)
    }
  }

  return (
    <div ref={picker} className="picker">
      <p className="picker-head">
        {at ? <button type="button" className="icon-button" aria-label="up one folder" title="up one folder"
          onClick={() => setAt(path.at(-2)?.id ?? '')}><Glyph name="up" /></button> : <Glyph name="folder" />}
        <span className="menu-label">{at ? path.map(({ name }) => name).join(' / ') || '…' : 'artifacts'}</span>
      </p>
      {!listing ? <p className="muted picker-note" role="status">loading…</p>
        : 'error' in listing ? <p className="form-error" role="alert">{listing.error}</p>
        : listing.folders.length === 0 ? <p className="muted picker-note">no folders inside.</p>
        : <ul className="picker-list">{listing.folders.map((folder) => <li key={folder.id}>
          <button type="button" className="menu-row" onClick={() => setAt(folder.id)}><Glyph name="folder" /><span className="menu-label">{folder.name}</span><Glyph name="chevron" /></button>
        </li>)}</ul>}
      <p className="form-error" role="alert">{error}</p>
      {here && loaded && !busy && !error ? <p className="muted picker-note">already in {name}</p> : (
        <button type="button" className="button primary" disabled={busy || !loaded} onClick={() => void move()}>
          {busy ? 'moving…' : `move to ${name}`}
        </button>
      )}
    </div>
  )
}

// Facts, download and delete, curl help and the preview of one file: the full page and the list's panel.
// `children` are extra actions placed after download.
export function ArtifactView({ artifact, onDeleted, children, deleteTrigger }: { artifact: Artifact; onDeleted: () => void; children?: ReactNode; deleteTrigger?: { current: HTMLButtonElement | null } }) {
  const [confirming, setConfirming] = useState(false)
  const [deleting, setDeleting] = useState(false)
  const [error, setError] = useState('')
  const deleteButton = useRef<HTMLButtonElement>(null)
  const cancelButton = useRef<HTMLButtonElement>(null)
  const restoreFocus = useRef(false)

  useEffect(() => {
    if (confirming) {
      cancelButton.current?.focus()
      restoreFocus.current = true
    } else if (restoreFocus.current) {
      deleteButton.current?.focus()
      restoreFocus.current = false
    }
  }, [confirming])

  useEffect(() => {
    if (!confirming || deleting) return
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented || underModal()) return
      event.preventDefault()
      setConfirming(false)
    }
    // Capture: escape cancels the confirm before the list's panel sees it and closes.
    window.addEventListener('keydown', onKeyDown, true)
    return () => window.removeEventListener('keydown', onKeyDown, true)
  }, [confirming, deleting])

  const download = `curl -o ${shellQuote(artifact.name)} ${shellQuote(`${window.location.origin}${artifact.download_url}`)}`

  async function remove() {
    setDeleting(true)
    setError('')
    try {
      const response = await fetch(`/artifacts/api/files/${encodeURIComponent(artifact.id)}`, { method: 'DELETE' })
      if (!response.ok && response.status !== 404) throw new Error(errorText(response.status, await response.text()))
      onDeleted()
    } catch (error) {
      setError(failure(error))
      setDeleting(false)
    }
  }

  return (
    <>
      <ArtifactMeta artifact={artifact} />

      <div className="artifact-actions">
        <a className="button primary" href={artifact.download_url} download={artifact.name}>download</a>
        <MoveTo artifact={artifact} />
        {children}
        {canPublish(artifact) && <PublishSource kind="artifact" source={artifact} />}
        {confirming ? (
          <span className="confirm" role="alert">
            <span>delete this file? this cannot be undone.</span>
            <button type="button" className="button danger" onClick={() => void remove()} disabled={deleting}>{deleting ? 'deleting…' : 'delete'}</button>
            <button ref={cancelButton} type="button" className="button ghost" onClick={() => setConfirming(false)} disabled={deleting}>cancel</button>
          </span>
        ) : (
          <button ref={(node) => { deleteButton.current = node; if (deleteTrigger) deleteTrigger.current = node }} type="button" className="button" onClick={() => setConfirming(true)}>delete</button>
        )}
      </div>
      <p className="form-error" role="alert">{error}</p>
      <Curl copy={download}>{download}</Curl>

      <div className="preview">
        <Preview artifact={artifact} />
      </div>
    </>
  )
}
