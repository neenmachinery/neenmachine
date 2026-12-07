import { useEffect, useRef, useState } from 'react'
import { Link, useLocation, useNavigate, useParams } from 'react-router'
import { HtmlFrame } from '../ArtifactPreview'
import { notice } from '../notice'
import { Time } from '../Time'
import { size } from '../size'
import { Button, Glyph, ignoreHotkey, Menu, PageState, underModal } from '../ui'
import { copyText } from './artifactCommands'
import { Publication, RevokePublication } from './pagePublication'
import { lastRead, pagesOffline, usePages } from './pagesQuery'
import './pageReader.css'

// One published page, full width under one slim bar. The page runs in its sandboxed frame; this bar is the only app chrome.
export function Component() {
  const { id = '' } = useParams()
  const navigate = useNavigate()
  const { state } = useLocation()
  const { query, online } = usePages()
  const page = query.data?.find(page => page.id === id)
  const more = useRef<HTMLButtonElement>(null)
  const [dialog, setDialog] = useState<'replace' | 'revoke'>()
  // From the library, back is history back, so its search and scroll come back too; from elsewhere it opens the library.
  const back = () => void (state?.library ? navigate(-1) : navigate('/pages'))

  useEffect(() => { lastRead.id = id }, [id])
  useEffect(() => {
    // Keys pressed inside the page's frame never reach the app; the back control is the way out from there.
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented || ignoreHotkey(event) || underModal()) return
      event.preventDefault()
      back()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  })

  if (!page) {
    if (query.isPending && online) return <main className="page-reader"><title>pages · neenmachine</title><p className="page-reader-state muted" role="status">loading page…</p></main>
    const message = !online ? `${pagesOffline} this page is not in the saved results.`
      : query.isError ? 'could not load this page.' : 'the link is wrong, or the page is no longer published.'
    return <PageState title={query.isError || !online ? 'page unavailable' : 'page not found'} page="pages" role={query.isError ? 'alert' : undefined} message={message}
      action={<>{query.isError && <Button disabled={!online} busy={query.isFetching} onClick={() => void query.refetch()}>retry</Button>}<Link className="button" to="/pages">back to pages</Link></>} />
  }

  // A menu item gives focus to the menu button first, so a dialog it opens returns focus there.
  const open = (next: 'replace' | 'revoke') => () => { more.current?.focus(); setDialog(next) }
  return <main className="page-reader">
    <title>{`${page.title} · neenmachine`}</title>
    <header className="page-reader-bar">
      <button type="button" className="icon-button" aria-label="back to pages" title="back to pages (esc)" onClick={back}><span aria-hidden="true">←</span></button>
      <h1>{page.title}</h1>
      <a className="button" href={page.url} target="_blank" rel="noopener noreferrer">open live page</a>
      <Menu label="page actions" trigger={<button ref={more} type="button" className="icon-button" aria-label="page actions" title="page actions"><Glyph name="more" /></button>}
        note={<>updated <Time iso={page.updated_at} /><br />{page.file_count} {page.file_count === 1 ? 'file' : 'files'} · {size(page.size)}{!online && <><br />{pagesOffline}</>}</>}>
        <button type="button" onClick={() => void copyText(page.url, `cannot copy here. the link is ${page.url}`)}>copy link</button>
        <button type="button" disabled={!online} onClick={open('replace')}>replace…</button>
        <button type="button" disabled={!online} onClick={open('revoke')}>revoke…</button>
      </Menu>
    </header>
    <HtmlFrame key={page.updated_at} name={page.title} src={page.url} canShowSource={false} />
    {dialog === 'replace' && <Publication command={{ action: 'replace', page }} onClose={() => setDialog(undefined)} onSaved={() => {}} />}
    {dialog === 'revoke' && <RevokePublication page={page} onClose={() => setDialog(undefined)} onRevoked={() => {
      lastRead.id = ''
      notice.success('page revoked. its published link no longer works.')
      void navigate('/pages', { replace: true })
    }} />}
  </main>
}
