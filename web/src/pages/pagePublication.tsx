import { type FormEvent, useEffect, useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router'
import { UnknownWrite } from '../api'
import { Dialog } from '../Dialog'
import { Time } from '../Time'
import { notice } from '../notice'
import { Select } from '../ui'
import { ArtifactRefusal } from './artifactCommands'
import { type Crumb } from './artifactsApi'
import { pageLink, type PageSource, type PublishedPage, type SourceKind } from './pagesApi'
import { pagesOffline, usePages, usePageWrite } from './pagesQuery'
import { usePublicationDraft } from './publicationDraft'
import { PublicationFile, PublicationSource } from './publicationSource'

export { canPublish } from './publicationSource'

type Command = { action: 'publish'; kind?: never } | { action: 'publish'; kind: SourceKind; source: Crumb } |
  { action: 'replace'; page: PublishedPage }

const sourceKinds = [{ value: 'upload', label: 'upload file' }, { value: 'artifact', label: 'artifact' }, { value: 'folder', label: 'folder' }]

function PublishLimits() {
  return <details className="publish-limits">
    <summary>publishing limits</summary>
    <p>use a standalone HTML file, or a ZIP or folder with <code>index.html</code> at its root. use relative asset paths.</p>
    <p>no authored <code>&lt;base&gt;</code>, direct workers (including module workers), forms, popups, persistent storage, or server router fallback.</p>
    <p>external loads are limited to scripts and styles from cdn.jsdelivr.net, unpkg.com, cdnjs.cloudflare.com, and esm.sh.</p>
  </details>
}

// Server messages may lack a final period ("invalid ZIP archive"); the draft note follows as its own sentence.
const sentence = (text: string) => /[.!?]$/.test(text) ? text : `${text}.`

export function RevokePublication({ page, onClose, onRevoked }: {
  page: PublishedPage; onClose: () => void; onRevoked: () => void
}) {
  const { online } = usePages('', false)
  const write = usePageWrite()
  return <Dialog open title={`revoke ${page.title}?`} intent="danger" busy={write.isPending} className="publication" onOpenChange={onClose}
    description="the published link will stop working. revocation is irreversible.">
    {(cancel, complete) => <form onSubmit={event => {
      event.preventDefault()
      write.mutate({ revoke: page }, { onSuccess: () => complete(onRevoked) })
    }}>
      {!online && <p role="status">{pagesOffline}</p>}
      {write.error && <p className="form-error" role="alert">{write.error.message}</p>}
      <div className="actions">{cancel}<button type="submit" className="button danger"
        disabled={!online || write.isPending || write.error instanceof UnknownWrite}>{write.isPending ? 'revoking…' : 'revoke page'}</button></div>
    </form>}
  </Dialog>
}

export function Publication({ command, onClose, onSaved }: {
  command: Command; onClose: () => void; onSaved?: (page: PublishedPage) => void
}) {
  const navigate = useNavigate()
  const replace = command.action === 'replace' ? command.page : undefined
  const seed = command.action === 'publish' && command.kind ? command : undefined
  const { query, online } = usePages('', !!replace)
  const server = replace && query.data?.find(page => page.id === replace.id)
  const write = usePageWrite()
  const { draft, dirty, stale, blocker, edit, flush, clear } = usePublicationDraft(
    replace ? `replace:${replace.id}` : seed ? `${seed.kind}:${seed.source.id}` : 'new',
    replace ? server?.updated_at ?? replace.updated_at : 'new',
    { kind: seed?.kind ?? '', source: seed?.source.id ?? '', name: seed?.source.name ?? '', title: seed?.source.name ?? '', step: 1 }, write.isPending)
  const [closeForHistory, setCloseForHistory] = useState(false)
  const cleanHistory = blocker.state === 'blocked' && !dirty && !write.isPending
  useEffect(() => { if (cleanHistory) setCloseForHistory(true) }, [cleanHistory])
  const [file, setFile] = useState<File>()
  const step = draft.kind === 'upload' && !file && draft.step === 3 ? 2 : draft.step
  const stage = useRef<HTMLHeadingElement>(null)
  const leaving = useRef(false)
  const lastStep = useRef(step)
  useEffect(() => {
    if (step !== lastStep.current) stage.current?.focus()
    lastStep.current = step
  }, [step])

  const label = replace ? 'replace page' : 'publish page'
  const sourceReady = draft.kind === 'upload' ? !!file : !!draft.source
  const unknown = !write.isPending && !!draft.awaitingResult
  const conflict = write.error instanceof ArtifactRefusal && write.error.status === 409
  const missing = !!replace && !!query.data && !server
  const uncertainServer = conflict && !!replace && query.isError
  const blocked = !online || write.isPending || stale || missing || unknown || uncertainServer

  function submit(event: FormEvent, saved: (page: PublishedPage) => void) {
    event.preventDefault()
    if (blocked || !draft.kind) return
    if (step === 1) return edit({ step: 2 })
    if (!sourceReady) return
    if (step === 2 && !replace) return edit({ step: 3 })
    const title = draft.title.trim()
    if (!replace && !title) return
    const source = draft.kind === 'upload' ? uploadSource(file!, replace ? undefined : title) : { kind: draft.kind, id: draft.source, title }
    edit({ awaitingResult: true })
    flush()
    write.mutate({ source, replace: server ?? replace }, {
      onSuccess: page => {
        if (!page) return
        clear()
        saved(page)
      },
      onError: error => {
        if (!(error instanceof UnknownWrite)) { edit({ awaitingResult: false }); flush() }
      },
    })
  }

  return <>
    <Dialog open={!closeForHistory} title={label} onOpenChange={() => { if (cleanHistory) blocker.reset(); flush(); onClose() }} busy={write.isPending} className="publication"
      closeLabel={dirty ? 'close and keep draft' : 'cancel'} description={replace && <>replace the files for <strong>{replace.title}</strong>. the published link stays the same.</>}>
      {(cancel, complete) => <form onSubmit={event => submit(event, page => complete(() => {
        notice.success(replace ? 'page replaced. the published link is unchanged.' : 'page published.')
        if (onSaved) onSaved(page)
        else void navigate(pageLink(page.id))
      }))}>
        {!online && <p role="status">{pagesOffline}</p>}
        {missing && <p role="alert">this page is no longer published. the replacement draft was not saved to the server.</p>}
        {(write.error || unknown) && <div className="form-error" role="alert">
          <p>{sentence(unknown ? 'status unknown. check published pages before retrying.' : conflict ? `server conflict: ${write.error?.message}` : write.error?.message ?? '')} your draft is kept.</p>
          {uncertainServer ? <button type="button" className="button" onClick={() => void query.refetch()}>retry page refresh</button> : (conflict || unknown) && <p>{server ? <>current published page: {server.title}, updated <Time iso={server.updated_at} />.</>
            : 'the publication list shows server content, not this draft.'}</p>}
          {unknown && <button type="button" className="button" onClick={() => { write.reset(); edit({ awaitingResult: false }) }}>i checked published pages</button>}
        </div>}
        {stale ? <div className="publication-review">
          <p>draft saved <Time iso={new Date(draft.savedAt).toISOString()} />. its server version differs from the current page.</p>
          <p>draft source: <strong>{draft.name}</strong>. current published page: <strong>{server?.title ?? replace?.title}</strong>.</p>
          <button type="button" className="button" onClick={() => edit({})}>apply saved draft</button>
        </div> : <fieldset disabled={write.isPending} className="publication-stage">
          <h3 ref={stage} tabIndex={-1}>{step === 1 ? 'choose the source kind' : step === 2 ? 'choose the source' : 'name the page'}</h3>
          {step === 1 && <Select label="source kind" value={draft.kind} options={sourceKinds} onValueChange={value => {
            if (value === draft.kind) return
            const kind = value as typeof draft.kind
            setFile(undefined)
            edit({ kind, source: kind === seed?.kind ? seed?.source.id ?? '' : '', name: kind === seed?.kind ? seed?.source.name ?? '' : '' })
          }} />}
          {step === 2 && (draft.kind === 'upload' ? <PublicationFile file={file} previous={draft.name} disabled={write.isPending} onFile={next => {
            setFile(next)
            edit({ step: 2, name: next.name, title: draft.title || next.name.replace(/\.(html?|zip)$/i, '') })
          }} /> : draft.kind && <PublicationSource key={draft.kind} kind={draft.kind} source={draft.source ? { id: draft.source, name: draft.name } : undefined}
            onSource={({ id, name }) => edit({ source: id, name, title: draft.title || name })} />)}
          {step === 3 && <label>title<input className="input" name="title" autoComplete="off" required value={draft.title}
            onChange={event => edit({ title: event.currentTarget.value })} /></label>}
        </fieldset>}
        {step === 2 && !stale && <PublishLimits />}
        <div className="actions">
          {cancel}
          {step > 1 && !stale && <button type="button" className="button" disabled={write.isPending} onClick={() => edit({ step: step === 3 ? 2 : 1 })}>back</button>}
          {dirty && <button type="button" className="button ghost" disabled={write.isPending} onClick={() => {
            setFile(undefined); write.reset(); clear(true)
          }}>discard draft</button>}
          {!stale && <button type="submit" className="button primary" disabled={blocked || !draft.kind || (step > 1 && !sourceReady) || (step === 3 && !draft.title.trim())}>
            {write.isPending ? replace ? 'replacing…' : 'publishing…' : step === 1 || (step === 2 && !replace) ? 'continue' : label}
          </button>}
        </div>
        {!write.isPending && <Link className="publication-exit" to={seed ? '/pages' : '/artifacts'}>{seed ? 'view pages' : 'view artifacts'}</Link>}
      </form>}
    </Dialog>
    {blocker.state === 'blocked' && !cleanHistory && <Dialog open title={write.isPending ? 'publication in progress' : 'leave this draft?'} initialFocus="cancel"
      closeLabel="keep editing" onOpenChange={() => { if (!leaving.current) blocker.reset?.() }} description={write.isPending ? 'wait for the current request to finish.' : 'keep the draft in this tab, or discard it before leaving.'}>
      {(cancel, complete) => <div className="actions">{cancel}{!write.isPending && <>
        <button type="button" className="button danger" onClick={() => { leaving.current = true; complete(() => { clear(); onClose(); blocker.proceed?.() }) }}>discard and leave</button>
        <button type="button" className="button primary" onClick={() => { leaving.current = true; complete(() => { flush(); onClose(); blocker.proceed?.() }) }}>leave and keep draft</button>
      </>}</div>}
    </Dialog>}
  </>
}

function uploadSource(file: File, title?: string): PageSource {
  const body = new FormData()
  body.set('file', file)
  if (title) body.set('title', title)
  return body
}
