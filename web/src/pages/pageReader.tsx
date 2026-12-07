import { useEffect, useRef, useState } from 'react'
import { Link, useLocation, useNavigate, useParams } from 'react-router'
import { HtmlFrame } from '../ArtifactPreview'
import { notice } from '../notice'
import { Time } from '../Time'
import { size } from '../size'
import { Button, Glyph, ignoreHotkey, Menu, PageState, underModal } from '../ui'
import { copyText } from './artifactCommands'
import { Publication, RevokePublication } from './pagePublication'
import { type PublishedPage } from './pagesApi'
import { lastRead, pagesOffline, usePages } from './pagesQuery'
import './pageReader.css'

// One published page, full width under one slim bar. The page runs in its sandboxed frame; this bar is the only app chrome.
export function Component() {
  const { id = '' } = useParams()
  const navigate = useNavigate()
  const { state } = useLocation()
  const { query, online } = usePages()
  const more = useRef<HTMLButtonElement>(null)
  // The dialog keeps its page: a revocation drops the page from the list before the dialog closes, and the reader stays until then.
  const [dialog, setDialog] = useState<{ action: 'replace' | 'revoke'; page: PublishedPage }>()
  const page = query.data?.find(page => page.id === id) ?? dialog?.page
  // From the library, back is history back, so its search and scroll come back too; from elsewhere it opens the library.
  const back = () => void (state?.library ? navigate(-1) : navigate('/pages'))

  useEffect(() => { lastRead.id = id }, [id])
  useEffect(() => {
    // Keys pressed inside the page's frame never reach the app; the back control (shift+tab from the frame) is the way out from there.
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented || ignoreHotkey(event) || underModal()) return
      event.preventDefault()
      back()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  })

  const dialogs = <>
    {dialog?.action === 'replace' && <Publication command={{ action: 'replace', page: dialog.page }} onClose={() => setDialog(undefined)} onSaved={() => {}} />}
    {dialog?.action === 'revoke' && <RevokePublication page={dialog.page} onClose={() => setDialog(undefined)} onRevoked={() => {
      lastRead.id = ''
      notice.success('page revoked. its published link no longer works.')
      void navigate('/pages', { replace: true })
    }} />}
  </>

  if (!page) {
    if (query.isPending && online) return <main className="page-reader"><title>pages · neenmachine</title><p className="page-reader-state muted" role="status">loading page…</p></main>
    const message = !online ? `${pagesOffline} this page is not in the saved results.`
      : query.isError ? 'could not load this page.' : 'the link is wrong, or the page is no longer published.'
    return <PageState title={query.isError || !online ? 'page unavailable' : 'page not found'} page="pages" role={query.isError ? 'alert' : undefined} message={message}
      action={<>{query.isError && <Button disabled={!online} busy={query.isFetching} onClick={() => void query.refetch()}>retry</Button>}<Link className="button" to="/pages">back to pages</Link></>} />
  }

  // A menu item gives focus to the menu button first, so a dialog it opens returns focus there.
  const open = (action: 'replace' | 'revoke') => () => { more.current?.focus(); setDialog({ action, page }) }
  return <main className="page-reader">
    <title>{`${page.title} · neenmachine`}</title>
    <header className="page-reader-bar">
      <h1>{page.title}</h1>
      <a className="button" href={page.url} target="_blank" rel="noopener noreferrer" aria-label="open live page">open<span className="page-reader-wide"> live page</span></a>
      <Menu label="page actions" trigger={<button ref={more} type="button" className="icon-button" aria-label="page actions" title="page actions"><Glyph name="more" /></button>}
        note={<><span className="page-reader-link">{page.url}</span><br />updated <Time iso={page.updated_at} /><br />{page.file_count} {page.file_count === 1 ? 'file' : 'files'} · {size(page.size)}{!online && <><br />{pagesOffline}</>}</>}>
        <button type="button" onClick={() => void copyText(page.url, 'cannot copy here. open this menu again and select the link under the actions.')}>copy link</button>
        <button type="button" disabled={!online} onClick={open('replace')}>replace…</button>
        <button type="button" disabled={!online} onClick={open('revoke')}>revoke…</button>
      </Menu>
      {/* Last in the bar, so shift+tab from the page frame (which keeps Escape) lands on it; CSS shows it first. */}
      <button type="button" className="button ghost page-reader-back" aria-label="back to pages" title="back to pages (esc)" onClick={back}><span aria-hidden="true">←</span> pages</button>
    </header>
    <HtmlFrame key={page.updated_at} name={page.title} src={page.url} canShowSource={false} />
    {dialogs}
  </main>
}
