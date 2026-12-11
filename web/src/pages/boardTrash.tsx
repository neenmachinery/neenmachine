import { type RefObject, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Link, type LoaderFunctionArgs, useLoaderData, useNavigate } from 'react-router'
import { Dialog, openDialog } from '../Dialog'
import { ListMore, ListRows } from '../ListDetail'
import { focusLost, notice } from '../notice'
import { actsOnOnePress, isSecondPress } from '../onePress'
import { Ago } from '../Time'
import { buttonStyle, Button, ContentHeader } from '../ui'
import { BoardFailure, type BoardSummary, listTrash, purgeBoard, restoreBoard, type TrashedBoard, trashBoard } from './boardApi'

export const PAGE_SIZE = 50
// Its own path, so the shell moves focus to its heading like any page change.
export const boardTrashPath = '/board/trash'
type Page<T> = { items: T[]; total: number; offset: number }

export const failure = (error: unknown) => error instanceof Error && !(error instanceof TypeError) ? error.message : 'the board service did not answer. try again.'
const goneFromTrash = (error: unknown) => error instanceof BoardFailure && error.status === 404

// Server-first, like artifacts: the notice acknowledges at once, then offers undo through the trash restore. False when the move failed.
export async function moveBoardToTrash(board: { id: string; title: string }, onTrashed: () => void, onRestored: (board: BoardSummary) => void) {
  const id = `board-trash:${board.id}`
  notice.loading(`moving ${board.title} to trash…`, { id })
  try {
    await trashBoard(board.id)
  } catch (error) {
    notice.error(failure(error), { id })
    return false
  }
  onTrashed()
  notice.undo(`moved ${board.title} to trash.`, { id, duration: 6000, undo: () => void restoreBoard(board.id).then(onRestored,
    (error) => notice.error(`could not restore ${board.title}. ${failure(error)}`, { id })) })
  return true
}

// One page of a board list, older pages on demand. Rows that leave or come back keep the next page's offset right.
export function usePages<T extends { id: string }>(initial: Page<T>, load: (offset: number) => Promise<Page<T>>) {
  const [page, setPage] = useState({ items: initial.items, total: initial.total, offset: initial.offset + initial.items.length })
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const loadOlder = async () => {
    setLoading(true)
    setError('')
    try {
      const next = await load(page.offset)
      setPage((current) => {
        const ids = new Set(current.items.map((item) => item.id))
        return { items: [...current.items, ...next.items.filter((item) => !ids.has(item.id))], total: next.total, offset: next.offset + next.items.length }
      })
    } catch (error) {
      setError(failure(error))
    } finally {
      setLoading(false)
    }
  }
  // Every loaded row left but older pages remain: show them instead of an empty list.
  useEffect(() => { if (!page.items.length && page.total > 0) void loadOlder() }, [page.items.length, page.total])
  // A row that already left (a second restore, a race with another tab) changes nothing.
  const remove = (id: string) => setPage((current) => current.items.some((item) => item.id === id)
    ? { items: current.items.filter((item) => item.id !== id), total: current.total - 1, offset: current.offset - 1 } : current)
  const insert = (item: T, at: number) => setPage((current) => {
    const rest = current.items.filter(({ id }) => id !== item.id)
    const added = rest.length === current.items.length ? 1 : 0
    return { items: [...rest.slice(0, at), item, ...rest.slice(at)], total: current.total + added, offset: current.offset + added }
  })
  const { items, total } = page
  return { items, total, remove, insert, loadOlder, more: loading ? 'loading' : error || (items.length < total ? 'idle' : 'done') }
}

// A double tap acts once: its second tap lands where the row left, on the row that moved into place. A click on the
// list's links and buttons is dropped when it is the second press of a double press (onePress) and a row left since
// the click before it.
export function rowSettle(list: () => Element | null | undefined) {
  let left = false
  return {
    left() { left = true },
    click(event: MouseEvent) {
      const leftSince = left
      left = false
      const target = event.target as Element | null
      if (!leftSince || !isSecondPress(event) || !target || !list()?.contains(target) || !target.closest('a, button')) return
      event.preventDefault()
      event.stopPropagation()
    },
  }
}

// Focus for rows that leave or come back: a row that leaves while it holds focus hands it to the next row (the previous
// at the end, `fallback` when none is left); a row that comes back takes focus when focus was lost or in the list.
// A keyed leave lands on the same control in the next row (its trash, not its link), so the next Enter does the same thing.
export function useRowFocus(list: RefObject<HTMLUListElement | null>, rows: { id: string }[], fallback: () => HTMLElement | null | undefined) {
  const shown = useRef(rows)
  shown.current = rows
  const target = useRef<{ id: string | null; control: number }>(undefined)
  const row = (id: string) => list.current?.querySelector<HTMLElement>(`[data-board="${CSS.escape(id)}"]`)
  const controls = (id: string) => [...row(id)?.querySelectorAll<HTMLElement>('a, button') ?? []]
  const [settle] = useState(() => rowSettle(() => list.current))
  // Capture on the document runs before React's root listener, so no row action sees the dropped click.
  useEffect(() => {
    document.addEventListener('click', settle.click, true)
    return () => document.removeEventListener('click', settle.click, true)
  }, [settle])
  useLayoutEffect(() => {
    const next = target.current
    if (!next) return
    target.current = undefined
    ;(next.id === null ? fallback() : controls(next.id)[next.control])?.focus()
  }, [rows])
  return {
    // `held`: the row's own control had focus, even if a dialog it opened has it now.
    leaving(id: string, held = false) {
      const at = shown.current.findIndex((item) => item.id === id)
      settle.left()
      const active = document.activeElement as HTMLElement | null
      const keyed = active?.matches(':focus-visible') ? controls(id).indexOf(active) : -1
      if (at >= 0 && (held || focusLost() || row(id)?.contains(active)))
        target.current = { id: (shown.current[at + 1] ?? shown.current[at - 1])?.id ?? null, control: Math.max(keyed, 0) }
      return at
    },
    arriving(id: string) {
      if (focusLost() || list.current?.contains(document.activeElement)) target.current = { id, control: 0 }
    },
  }
}

const day = 86_400_000
const purges = (iso: string) => {
  const days = Math.ceil((new Date(iso).getTime() - Date.now()) / day)
  return days <= 0 ? 'purges today' : `purges in ${days} ${days === 1 ? 'day' : 'days'}`
}

export const loader = ({ request }: LoaderFunctionArgs) => listTrash(PAGE_SIZE, 0, request.signal)

// /board/trash: boards moved to trash, newest first. Restore brings one back; delete permanently is final.
export function Component() {
  const navigate = useNavigate()
  const pages = usePages(useLoaderData<typeof loader>(), (offset) => listTrash(PAGE_SIZE, offset))
  const list = useRef<HTMLUListElement>(null)
  const close = useRef<HTMLAnchorElement>(null)
  const focus = useRowFocus(list, pages.items, () => close.current)
  const [busy, setBusy] = useState<ReadonlySet<string>>(new Set())
  // The board whose last restore failed.
  const [failed, setFailed] = useState<string>()
  const [purging, setPurging] = useState<TrashedBoard>()
  const gone = (board: TrashedBoard, held = false) => {
    focus.leaving(board.id, held)
    pages.remove(board.id)
  }

  const restore = async (board: TrashedBoard) => {
    if (busy.has(board.id)) return
    setBusy((current) => new Set(current).add(board.id))
    setFailed(undefined)
    try {
      await restoreBoard(board.id)
      gone(board)
      notice.success(`restored ${board.title}.`, { action: { label: 'open', run: () => void navigate(`/board/${encodeURIComponent(board.id)}`) } })
    } catch (error) {
      if (goneFromTrash(error)) {
        gone(board)
        notice.error(`${board.title} was already restored or deleted.`)
      } else {
        notice.error(`could not restore ${board.title}. ${failure(error)}`)
        setFailed(board.id)
      }
    } finally {
      setBusy((current) => { const next = new Set(current); next.delete(board.id); return next })
    }
  }

  return (
    <main className="page max-w-none p-0">
      <title>trash · board · neenmachine</title>
      <ContentHeader title="board trash">
        <Link ref={close} data-primitive="" data-ui="button" className={`${buttonStyle} button ghost min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`} to="/board">close trash</Link>
      </ContentHeader>
      <div className="box-border w-full max-w-[44rem] px-gutter pt-[24px] pb-[64px] [@media(width<=480px)]:pt-[16px]">
        <section className="[&>.list-note]:mt-[12px] [&>.list-note]:p-0" aria-labelledby="trash-heading">
          <h2 className="mx-[8px] mt-[24px] mb-[8px] text-[13px]/[18px]" id="trash-heading">in trash</h2>
          {pages.total === 0 ? (
            <div className="m-0 border-y [border-block-style:solid] border-line-soft px-[8px] py-[16px] text-muted"><p className="m-0 text-fg">trash is empty</p><p className="m-0">boards you move to trash stay here for 30 days.</p></div>
          ) : (<>
            <p className="mx-[8px] mt-0 mb-[12px] text-muted">boards in trash are deleted permanently after 30 days.</p>
            <ul ref={list} className="m-0 list-none border-t [border-top-style:solid] border-line-soft p-0">
              {pages.items.map((board) => (
                <li key={board.id} data-board={board.id} className="flex flex-wrap items-center gap-x-[16px] gap-y-[6px] border-b [border-bottom-style:solid] border-line-soft py-[6px] pl-[8px]">
                  <span className="grid min-w-0 flex-1 gap-[2px] [@media(width<=480px)]:basis-full">
                    <span className="min-w-0 truncate [@media(width<=480px)]:w-full [@media(width<=480px)]:whitespace-normal [@media(width<=480px)]:wrap-anywhere">{board.title}</span>
                    <span className="flex flex-none gap-[12px] whitespace-nowrap font-mono text-[12px]/[18px] text-muted [@media(width<=480px)]:w-full [@media(width<=480px)]:gap-[8px] flex-wrap gap-y-0"><span>deleted <Ago iso={board.deleted_at} /></span><span>{purges(board.purge_at)}</span></span>
                  </span>
                  <span className="board-trash-actions ml-auto flex flex-none gap-[4px]">
                    <Button ref={actsOnOnePress} busy={busy.has(board.id)} failed={failed === board.id} aria-label={`restore ${board.title}`} onClick={() => void restore(board)}>
                      {busy.has(board.id) ? 'restoring…' : 'restore'}</Button>
                    <Button className="danger" aria-haspopup="dialog" aria-label={`delete ${board.title} permanently`}
                      disabled={busy.has(board.id)} onClick={(event) => openDialog(event, () => setPurging(board))}>delete permanently</Button>
                  </span>
                </li>
              ))}
            </ul>
          </>)}
          <ListRows value={() => list.current?.querySelectorAll<HTMLElement>('li > .board-trash-actions > button:first-child') ?? []}>
            <ListMore label="older boards" onLoad={() => void pages.loadOlder()} more={pages.more}>
              <span className="font-mono text-[12px]/[18px] tabular-nums text-muted">{pages.items.length} of {pages.total}</span>
            </ListMore>
          </ListRows>
        </section>
      </div>
      {purging && <PurgeDialog board={purging} onClose={() => setPurging(undefined)} onPurged={(already) => {
        gone(purging, true)
        if (already) notice.error(`${purging.title} was already restored or deleted.`)
        else notice.success(`deleted ${purging.title} permanently.`)
      }} />}
    </main>
  )
}

function PurgeDialog({ board, onClose, onPurged }: { board: TrashedBoard; onClose: () => void; onPurged: (already: boolean) => void }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  return <Dialog open title={`delete ${board.title} permanently?`} intent="danger" busy={busy} onOpenChange={onClose}
    description="the board and its history are deleted. this cannot be undone.">
    {(cancel, complete) => <>
      {error && <p className="form-error m-0 text-[12px] text-danger empty:hidden" role="alert">{error}</p>}
      <div className="actions flex flex-wrap items-center gap-1.5 dialog-actions mt-2.5">{cancel}
        <Button className="danger" busy={busy} onClick={async () => {
          setBusy(true)
          setError('')
          try {
            await purgeBoard(board.id)
            complete(() => onPurged(false))
          } catch (error) {
            if (goneFromTrash(error)) complete(() => onPurged(true))
            else setError(failure(error))
          } finally { setBusy(false) }
        }}>{busy ? 'deleting…' : 'delete permanently'}</Button>
      </div>
    </>}
  </Dialog>
}
