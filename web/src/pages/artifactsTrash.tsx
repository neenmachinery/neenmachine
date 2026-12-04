import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router'
import { Dialog } from '../Dialog'
import { ListDetail } from '../ListDetail'
import { notice } from '../notice'
import { SkeletonBody } from '../Skeleton'
import { size } from '../size'
import { Time } from '../Time'
import { CutStart, Glyph, PageHeader, SearchField } from '../ui'
import { useUrlSearch } from '../useUrlSearch'
import { Crumbs, When } from './artifacts'
import { failure } from './artifactCommands'
import { type Restored, type TrashEntry, kindLabel, restoredUrl } from './artifactsApi'
import { artifactWrite, restoreFromTrash, trashLimit, trashQuery, useArtifactsOnline } from './artifactsQuery'

type Row = { id: string; entry: TrashEntry; restored?: Restored }

const where = (entry: TrashEntry) => entry.path.map(({ name }) => name).join(' / ') || 'artifacts'
const type = (entry: TrashEntry) => entry.root_type === 'folder' ? 'folder' : kindLabel({ name: entry.name, mime: '', kind: entry.kind ?? 'other' })
const days = (iso: string) => Math.max(0, Math.ceil((new Date(iso).getTime() - Date.now()) / 86_400_000))
const purges = (entry: TrashEntry) => `purges in ${days(entry.purge_at)} d`
const contents = ({ folders, files, size: bytes }: TrashEntry) =>
  `${folders.toLocaleString('en-US')} ${folders === 1 ? 'folder' : 'folders'} · ${files.toLocaleString('en-US')} ${files === 1 ? 'file' : 'files'} · ${size(bytes)}`

// The artifacts Trash: one row per delete, newest first. Restore and permanent delete act on that delete only.
export function Trash() {
  const client = useQueryClient()
  const navigate = useNavigate()
  const online = useArtifactsOnline()
  const [box, setBox] = useUrlSearch({ drop: ['id'] })
  const [params, setParams] = useSearchParams()
  const search = params.get('q') ?? ''
  const query = useQuery(trashQuery(search.slice(0, 4096)))
  // Restored rows stay listed until the view closes, with where they went.
  const [restored, setRestored] = useState<Map<string, Row>>(new Map())
  const [purging, setPurging] = useState<TrashEntry>()
  const listed = query.data?.items ?? []
  const rows: Row[] = [...restored.values(), ...listed.filter(({ id }) => !restored.has(id)).map((entry) => ({ id: entry.id, entry }))]
  const show = (url: string) => void navigate(url)

  const restore = async (entry: TrashEntry) => {
    const result = await restoreFromTrash(client, entry, show)
    setRestored((prior) => new Map(prior).set(entry.id, { id: entry.id, entry, restored: result }))
  }

  return (
    <main className="artifacts artifacts-browser artifact-trash-view">
      <title>trash · artifacts · neenmachine</title>
      <PageHeader title={<Crumbs path={[]} current="trash" />}>
        <div className="artifact-search" role="search">
          <SearchField value={box} onChange={setBox} label="search trash by name" placeholder="search trash" />
        </div>
      </PageHeader>
      {!online && <p className="artifact-status" role="status">offline · changes are unavailable.</p>}
      {query.isPending ? <SkeletonBody shape="list-detail" status="loading trash…" />
        : query.isError && !query.data ? <div className="empty-state" role="alert">
          <p>{failure(query.error)}</p>
          <button type="button" className="button" onClick={() => void query.refetch()}>retry</button>
        </div>
        : <div className="artifact-workspace">
          <ListDetail items={rows} backLabel="back to trash" selectionMode="single"
            group={(row) => (row.restored ? 'restored' : 'in trash')}
            title={(row) => <><Glyph name={row.entry.root_type === 'folder' ? 'folder' : row.entry.kind ?? 'file'} />
              <span className="row-text"><span className="row-title">{row.restored?.name ?? row.entry.name}</span>
                {row.restored ? <span className="row-note">{row.restored.renamed_from ? `restored as ${row.restored.name}` : 'restored'}</span>
                  : <CutStart className="row-where">{where(row.entry)}</CutStart>}</span></>}
            meta={(row) => <>
              <span className="cell kind">{type(row.entry)}</span>
              <span className="cell size">{row.restored ? '' : purges(row.entry)}</span>
              <When iso={row.entry.deleted_at} />
            </>}
            href={() => null}
            panel={(id, row) => row
              ? <TrashPanel row={row} online={online} onRestore={() => restore(row.entry)} onPurge={() => setPurging(row.entry)} />
              : <p className="muted">this item is no longer in trash.</p>}
          >
            {!rows.length && <div className="empty-state">
              {search ? <><p>no matches</p><button type="button" className="button" onClick={() => setBox('')}>clear search</button></>
                : <><p>trash is empty</p><p className="muted">deleted files and folders stay here for 30 days.</p></>}
            </div>}
            {query.data && query.data.total > query.data.items.length && <p className="list-note" role="status">
              showing the newest {trashLimit} of {query.data.total.toLocaleString('en-US')}. search to find older items.</p>}
          </ListDetail>
        </div>}
      {purging && <PurgeDialog entry={purging} onClose={() => setPurging(undefined)} onPurged={() => {
        notice.success(`deleted ${purging.name} permanently.`)
        setParams((current) => { const next = new URLSearchParams(current); next.delete('id'); return next }, { replace: true })
      }} />}
    </main>
  )
}

function TrashPanel({ row: { entry, restored }, online, onRestore, onPurge }: {
  row: Row; online: boolean; onRestore: () => Promise<void>; onPurge: () => void
}) {
  const [busy, setBusy] = useState(false)
  return <>
    <p className="event-kind"><Glyph name={entry.root_type === 'folder' ? 'folder' : entry.kind ?? 'file'} />{type(entry)}</p>
    <h2 className="artifact-name">{restored?.name ?? entry.name}</h2>
    <dl className="facts">
      <div><dt>was in</dt><dd>{where(entry)}</dd></div>
      <div><dt>deleted</dt><dd><Time iso={entry.deleted_at} /></dd></div>
      {entry.root_type === 'folder' && <div><dt>contents</dt><dd>{contents(entry)}</dd></div>}
      {entry.root_type === 'file' && <div><dt>size</dt><dd>{size(entry.size)}</dd></div>}
      {!restored && <div><dt>purges</dt><dd>in {days(entry.purge_at)} days, on <Time iso={entry.purge_at} /></dd></div>}
    </dl>
    {restored ? <p role="status">
      {restored.renamed_from ? `restored as ${restored.name}, because ${restored.renamed_from} was taken there. ` : 'restored. '}
      <Link to={restoredUrl(restored)}>show in {restored.path.at(-1)?.name ?? 'artifacts'}</Link>
    </p> : <div className="artifact-actions">
      <button type="button" className="button primary" disabled={!online || busy} onClick={() => {
        setBusy(true)
        onRestore().catch(() => setBusy(false))
      }}>{busy ? 'restoring…' : 'restore'}</button>
      <button type="button" className="button danger" aria-haspopup="dialog" disabled={!online || busy} onClick={onPurge}>delete permanently</button>
    </div>}
  </>
}

function PurgeDialog({ entry, onClose, onPurged }: { entry: TrashEntry; onClose: () => void; onPurged: () => void }) {
  const client = useQueryClient()
  const online = useArtifactsOnline()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  return <Dialog open title={`delete ${entry.name} permanently?`} intent="danger" busy={busy} onOpenChange={onClose}
    description={`${entry.root_type === 'folder' ? `${contents(entry)}. ` : ''}this cannot be undone. published pages keep their own copy.`}>
    {(cancel, complete) => <>
      {error && <p className="form-error" role="alert">{error}</p>}
      <div className="actions dialog-actions">{cancel}
        <button type="button" className="button danger" disabled={busy || !online} onClick={async () => {
          setBusy(true)
          setError('')
          try {
            await artifactWrite(client, 'DELETE', `/trash/${encodeURIComponent(entry.id)}`)
            complete(onPurged)
          } catch (error) { setError(failure(error)) } finally { setBusy(false) }
        }}>{busy ? 'deleting…' : 'delete permanently'}</button>
      </div>
    </>}
  </Dialog>
}
