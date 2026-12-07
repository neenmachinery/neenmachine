import { type ReactNode, type Ref, useEffect, useRef, useState } from 'react'
import { Link, useLocation, useNavigate, useParams } from 'react-router'
import { HtmlFrame } from '../ArtifactPreview'
import { notice } from '../notice'
import { Time } from '../Time'
import { size } from '../size'
import { Button, Glyph, ignoreHotkey, Menu, PageState } from '../ui'
import { copyText } from './artifactCommands'
import { Publication, RevokePublication } from './pagePublication'
import { type PublishedPage } from './pagesApi'
import { pagesOffline, usePages, type LibraryState, type ReaderState } from './pagesQuery'
import './pageReader.css'

// Where back goes: the library entry the reader was opened from (with its search), else the library, focusing this page's row.
type Back = { to: string; state: LibraryState }

// One published page, full width under one slim bar. The page runs in its sandboxed frame; this bar is the only app chrome.
export function Component() {
  const { id = '' } = useParams()
  const navigate = useNavigate()
  const back: Back = { to: (useLocation().state as ReaderState | null)?.library ?? '/pages', state: { focus: id } }
  const { query, online } = usePages()
  const more = useRef<HTMLButtonElement>(null)
  const backLink = useRef<HTMLAnchorElement>(null)
  const [dialog, setDialog] = useState<{ action: 'replace' | 'revoke'; page: PublishedPage }>()
  // A revocation drops the page from the list before its dialog closes and the route changes; the reader keeps it until then.
  const [held, setHeld] = useState<PublishedPage>()
  const page = query.data?.find(page => page.id === id) ?? held

  useEffect(() => {
    // Keys pressed inside the page's frame never reach the app; shift+tab from the frame reaches the back control.
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || ignoreHotkey(event)) return
      event.preventDefault()
      void navigate(back.to, { state: back.state })
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  })

  if (!page) return <Missing pending={query.isPending && online} online={online} error={query.isError} back={back}
    retry={<Button disabled={!online} busy={query.isFetching} onClick={() => void query.refetch()}>retry</Button>} />

  const close = () => {
    setDialog(undefined)
    if (query.data?.some(page => page.id === id)) setHeld(undefined)
  }
  // A menu item gives focus to the menu button first, so a dialog it opens returns focus there.
  const open = (action: 'replace' | 'revoke') => () => { more.current?.focus(); setHeld(page); setDialog({ action, page }) }
  return <main className="page-reader">
    <title>{`${page.title} · neenmachine`}</title>
    <ReaderBar title={page.title} back={back} backRef={backLink}>
      <a className="button page-reader-open" href={page.url} target="_blank" rel="noopener noreferrer" aria-label="open live page">open<span className="page-reader-wide">live page</span></a>
      <Menu label="page actions" trigger={<button ref={more} type="button" className="icon-button" aria-label="page actions" title="page actions"><Glyph name="more" /></button>}
        note={<span className="page-reader-note"><strong>{page.title}</strong><span className="page-reader-link" title={page.url}>{page.url}</span>
          <span>updated <Time iso={page.updated_at} /> · {page.file_count} {page.file_count === 1 ? 'file' : 'files'} · {size(page.size)}</span>
          {!online && <span>{pagesOffline}</span>}</span>}>
        <button type="button" onClick={() => void copyText(page.url, 'cannot copy here. open this menu again and select the link under the actions.')}>copy link</button>
        <button type="button" disabled={!online} onClick={open('replace')}>replace…</button>
        <button type="button" className="danger" disabled={!online} onClick={open('revoke')}>revoke…</button>
      </Menu>
    </ReaderBar>
    {/* Shift+tab from the frame lands here and goes on to the back control; tab from the bar shows it as a way back. */}
    <Link className="button page-reader-skip" to={back.to} state={back.state} onFocus={event => { if (!event.relatedTarget) backLink.current?.focus() }}>back to pages</Link>
    <HtmlFrame key={page.updated_at} title={page.title} src={page.url} />
    {dialog?.action === 'replace' && <Publication command={{ action: 'replace', page: dialog.page }} onClose={close} onSaved={() => {}} />}
    {dialog?.action === 'revoke' && <RevokePublication page={dialog.page} onClose={close} onRevoked={() => {
      notice.success('page revoked. its published link no longer works.')
      void navigate(back.to, { replace: true })
    }} />}
  </main>
}

function ReaderBar({ title, back, backRef, loading, children }: { title: string; back: Back; backRef?: Ref<HTMLAnchorElement>; loading?: boolean; children?: ReactNode }) {
  return <header className="page-reader-bar">
    <Link ref={backRef} className="button ghost page-reader-back" to={back.to} state={back.state} aria-label="back to pages" title="back to pages (esc)"><span aria-hidden="true">←</span>pages</Link>
    {/* No heading while loading: the shell moves focus to the page's heading once it shows. */}
    {loading ? <p className="page-reader-title muted" role="status">{title}</p> : <h1 className="page-reader-title" title={title}>{title}</h1>}
    {children}
  </header>
}

// The list is still loading, or this page is not in it.
function Missing({ pending, online, error, back, retry }: { pending: boolean; online: boolean; error: boolean; back: Back; retry: ReactNode }) {
  if (pending) return <main className="page-reader"><title>pages · neenmachine</title><ReaderBar title="loading page…" back={back} loading /></main>
  const message = !online ? `${pagesOffline} this page is not in the saved results.`
    : error ? 'could not load this page.' : 'the link is wrong, or the page is no longer published.'
  return <PageState title={error || !online ? 'page unavailable' : 'page not found'} page="pages" role={error ? 'alert' : undefined} message={message}
    action={<div className="actions">{error && retry}<Link className="button" to={back.to}>back to pages</Link></div>} />
}
