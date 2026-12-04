import { openDialog } from '../Dialog'
import { useEffect, useRef, useState } from 'react'
import { type LoaderFunctionArgs, type ShouldRevalidateFunctionArgs, useLoaderData, useNavigate, useRevalidator, useSearchParams } from 'react-router'
import { InteractivePagePreview } from '../ArtifactPreview'
import { ListDetail } from '../ListDetail'
import { size } from '../size'
import { Time } from '../Time'
import { notice } from '../notice'
import { Glyph, PageHeader } from '../ui'
import { CopyPageUrl, DeletePublication, PageUrl, Publication } from './pagePublication'
import { listPages, pageLink, type PublishedPage } from './pagesApi'

export const loader = ({ request }: LoaderFunctionArgs) => listPages(request.signal)

export function shouldRevalidate({ currentUrl, nextUrl, defaultShouldRevalidate }: ShouldRevalidateFunctionArgs) {
  return currentUrl.search !== nextUrl.search ? false : defaultShouldRevalidate
}

export function Component() {
  const pages = useLoaderData<typeof loader>()
  const [params] = useSearchParams()
  const navigate = useNavigate()
  const { revalidate } = useRevalidator()
  const [upload, setUpload] = useState(false)
  const [deletedId, setDeletedId] = useState<string>()
  const [restoreUploadFocus, setRestoreUploadFocus] = useState(false)
  const uploadButton = useRef<HTMLButtonElement>(null)
  const selected = params.get('id')

  useEffect(() => {
    if (!deletedId) return
    if (selected && selected !== deletedId) {
      setDeletedId(undefined)
      return
    }
    if (selected || pages.some(({ id }) => id === deletedId)) return
    setDeletedId(undefined)
    setRestoreUploadFocus(true)
  }, [deletedId, pages, selected])

  // Focus on the render after ListDetail has closed the deleted page and finished its own handoff.
  useEffect(() => {
    if (!restoreUploadFocus) return
    setRestoreUploadFocus(false)
    uploadButton.current?.focus()
  }, [restoreUploadFocus])

  return <main className="pages">
    <title>pages · neenmachine</title>
    <PageHeader title="pages">
      <button ref={uploadButton} type="button" className="button primary" aria-haspopup="dialog" onClick={(event) => openDialog(event, () => setUpload(true))}><Glyph name="upload" />publish page</button>
    </PageHeader>
    <ListDetail items={pages} backLabel="back to pages" href={(page) => page.url}
      title={(page) => <><Glyph name="html" /><span className="row-text">
        <span className="row-title">{page.title}</span>
        <span className="row-page-url" title={page.url}>{page.url}</span>
      </span></>}
      meta={(page) => <span className="page-row-meta"><Time iso={page.updated_at} /><span>{page.file_count} {page.file_count === 1 ? 'file' : 'files'}</span><span>{size(page.size)}</span></span>}
      panel={(id, page) => page
        ? <PageDetail key={id} page={page} onDeleted={async () => {
          setDeletedId(id)
          await navigate('/pages', { replace: true })
          await revalidate()
        }} />
        : <><h2 className="artifact-name">page not found</h2><p className="muted">it was deleted, or the link is wrong.</p></>}
    >
      {!pages.length && <div className="empty-state"><p>no published pages yet. publish an HTML file or a ZIP, or publish from artifacts.</p></div>}
    </ListDetail>
    {upload && <Publication command={{ action: 'upload' }} onClose={() => setUpload(false)} onSaved={async (page) => {
      // Load the new record before selecting it, so the panel never shows a false "not found".
      await revalidate()
      await navigate(pageLink(page.id), { replace: !!selected })
      notice.success('page published.')
    }} />}
  </main>
}

function PageDetail({ page, onDeleted }: { page: PublishedPage; onDeleted: () => void }) {
  const { revalidate } = useRevalidator()
  const [action, setAction] = useState<'replace' | 'delete'>()
  const heading = useRef<HTMLHeadingElement>(null)
  useEffect(() => { heading.current?.focus({ preventScroll: true }) }, [])
  return <>
    <h2 className="artifact-name" ref={heading} tabIndex={-1}>{page.title}</h2>
    <p className="meta"><span>updated <Time iso={page.updated_at} /></span><span>{page.file_count} {page.file_count === 1 ? 'file' : 'files'}</span><span>{size(page.size)}</span></p>
    <PageUrl url={page.url} />
    <div className="preview">
      <InteractivePagePreview key={page.updated_at} name={page.title} src={page.url} actions={<div className="actions">
        <CopyPageUrl url={page.url} />
        <button type="button" className="button" aria-haspopup="dialog" onClick={(event) => openDialog(event, () => setAction('replace'))}>replace…</button>
        <button type="button" className="button" aria-haspopup="dialog" onClick={(event) => openDialog(event, () => setAction('delete'))}>delete…</button>
      </div>} />
    </div>
    {action === 'replace' && <Publication command={{ action, page }} onClose={() => setAction(undefined)} onSaved={async () => {
      await revalidate()
      heading.current?.focus({ preventScroll: true })
      notice.success('page replaced. the published link is unchanged.')
    }} />}
    {action === 'delete' && <DeletePublication page={page} onClose={() => setAction(undefined)}
      onDeleted={() => { notice.success('page deleted. the published link is revoked.'); onDeleted() }} />}
  </>
}
