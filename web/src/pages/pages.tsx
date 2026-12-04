import { useRef, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router'
import { HtmlFrame } from '../ArtifactPreview'
import { openDialog } from '../Dialog'
import { ListDetail } from '../ListDetail'
import { Time } from '../Time'
import { notice } from '../notice'
import { size } from '../size'
import { Glyph, PageHeader, SearchField } from '../ui'
import { CopyButton } from './artifactCommands'
import { Publication, RevokePublication } from './pagePublication'
import { pageLink, type PublishedPage } from './pagesApi'
import { pagePath, pagesOffline, usePages } from './pagesQuery'

export function Component() {
  const [params] = useSearchParams()
  const navigate = useNavigate()
  const [search, setSearch] = useState('')
  const [dialog, setDialog] = useState<'publish' | { replace: PublishedPage } | { revoke: PublishedPage }>()
  const publish = useRef<HTMLButtonElement>(null)
  const { query, items, online } = usePages(search)
  const selected = params.get('id')
  const close = () => setDialog(undefined)
  const publishButton = (ref?: typeof publish) => <button ref={ref} type="button" className="button primary" disabled={!online}
    aria-haspopup="dialog" onClick={event => openDialog(event, () => setDialog('publish'))}><Glyph name="upload" />publish page</button>
  const retry = <button type="button" className="button" disabled={!online || query.isFetching} onClick={() => void query.refetch()}>retry pages</button>

  return <main className={`pages${selected ? ' page-selected' : ''}`}>
    <title>pages · neenmachine</title>
    <PageHeader title="pages">{(!query.data || query.data.length > 0) && publishButton(publish)}</PageHeader>
    <ListDetail items={items} backLabel="back to pages" href={page => page.url}
      toolbar={<div className="pages-toolbar">
        {!!query.data?.length && <SearchField label="search pages" placeholder="search pages…" value={search} onChange={setSearch} />}
        {!online && <p className="muted" role="status">{pagesOffline}{query.data && ' showing saved results.'}</p>}
        {query.isError && <div className="pages-feedback" role="alert"><p>{query.data ? 'could not refresh pages. showing saved results.' : 'could not load pages.'}</p>{retry}</div>}
      </div>}
      title={page => <><Glyph name="html" /><span className="row-text"><span className="row-title">{page.title}</span>
        <span className="row-page-path">{pagePath(page)}</span></span></>}
      meta={() => <span className="page-row-state">published</span>}
      panel={id => {
        const page = query.data?.find(page => page.id === id)
        if (page) return <PageDetail page={page} online={online} onAction={setDialog} />
        if (!online) return <p role="status">{pagesOffline} this page is not in the saved results.</p>
        if (query.isError) return <div role="alert"><p>could not load this page.</p>{retry}</div>
        return query.isPending ? <p role="status">loading page…</p> : <><h2>page not found</h2><p className="muted">the link is wrong, or the page is no longer published.</p></>
      }}>
      {query.isPending && online && <p className="empty-state" role="status">loading pages…</p>}
      {!query.data?.length && query.data && <div className="empty-state"><p>no published pages yet. publish from an artifact, a folder, or an HTML or ZIP file.</p>{publishButton(publish)}</div>}
      {!!query.data?.length && !items.length && <div className="empty-state"><p>no matching pages.</p>
        <button type="button" className="button" onClick={() => setSearch('')}>clear search</button></div>}
    </ListDetail>
    {dialog === 'publish' && <Publication command={{ action: 'publish' }} onClose={close} onSaved={page => {
      setSearch('')
      void navigate(pageLink(page.id), { replace: !!selected })
    }} />}
    {typeof dialog === 'object' && ('replace' in dialog ? <Publication command={{ action: 'replace', page: dialog.replace }} onClose={close} onSaved={() => {}} />
      : <RevokePublication page={dialog.revoke} onClose={close} onRevoked={() => {
        notice.success('page revoked. its published link no longer works.')
        void Promise.resolve(navigate('/pages', { replace: true })).then(() => publish.current?.focus({ preventScroll: true }))
      }} />)}
  </main>
}

function PageDetail({ page, online, onAction }: {
  page: PublishedPage; online: boolean; onAction: (action: { replace: PublishedPage } | { revoke: PublishedPage }) => void
}) {
  return <>
    <h2 className="artifact-name">{page.title}</h2>
    <div className="actions page-link-actions">
      <a className="button primary" href={page.url} target="_blank" rel="noopener noreferrer">open live page</a>
      <CopyButton text={page.url} label="copy link" className="button primary" />
    </div>
    <p className="meta"><span>updated <Time iso={page.updated_at} /></span><span>{page.file_count} {page.file_count === 1 ? 'file' : 'files'}</span><span>{size(page.size)}</span></p>
    <div className="actions page-manage-actions">
      <button type="button" className="button" aria-haspopup="dialog" disabled={!online} onClick={event => openDialog(event, () => onAction({ replace: page }))}>replace…</button>
      <button type="button" className="button danger" aria-haspopup="dialog" disabled={!online} onClick={event => openDialog(event, () => onAction({ revoke: page }))}>revoke…</button>
    </div>
    {!online && <p className="muted" role="status">{pagesOffline}</p>}
    <div className="preview"><HtmlFrame key={page.updated_at} name={page.title} src={page.url} canShowSource={false} /></div>
  </>
}
