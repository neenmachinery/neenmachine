import { type RefObject, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router'
import { Dialog } from '../Dialog'
import { ListMore, ListRows } from '../ListDetail'
import { notice } from '../notice'
import { Ago } from '../Time'
import { Button, PageHeader } from '../ui'
import { BoardFailure, type BoardSummary, listTrash, purgeBoard, restoreBoard, type TrashedBoard, trashBoard } from './boardApi'

export const PAGE_SIZE = 50
export type Page<T> = { items: T[]; total: number; offset: number }

export const failure = (error: unknown) => error instanceof Error && !(error instanceof TypeError) ? error.message : 'the board service did not answer. try again.'
const goneFromTrash = (error: unknown) => error instanceof BoardFailure && error.status === 404

// Server-first, like artifacts: the notice acknowledges at once, then offers undo through the trash restore.
export async function moveBoardToTrash(board: { id: string; title: string }, onTrashed: () => void, onRestored: (board: BoardSummary) => void) {
  const id = `board-trash:${board.id}`
  notice.loading(`moving ${board.title} to trash…`, { id })
  try {
    await trashBoard(board.id)
  } catch (error) {
    notice.error(failure(error), { id })
    return
  }
  onTrashed()
  notice.undo(`moved ${board.title} to trash.`, { id, duration: 6000, undo: () => void restoreBoard(board.id).then(onRestored,
    (error) => notice.error(`could not restore ${board.title}. ${failure(error)}`, { id })) })
}

// One page of a board list, older pages on demand. Rows that leave or come back keep the next page's offset right.
export function usePages<T extends { id: string }>(initial: Page<T>, load: (offset: number) => Promise<Page<T>>) {
  const [items, setItems] = useState(initial.items)
  const [total, setTotal] = useState(initial.total)
  const [offset, setOffset] = useState(initial.offset + initial.items.length)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const loadOlder = async () => {
    setLoading(true)
    setError('')
    try {
      const page = await load(offset)
      setItems((current) => {
        const ids = new Set(current.map((item) => item.id))
        return [...current, ...page.items.filter((item) => !ids.has(item.id))]
      })
      setOffset(page.offset + page.items.length)
      setTotal(page.total)
    } catch (error) {
      setError(failure(error))
    } finally {
      setLoading(false)
    }
  }
  const remove = (id: string) => {
    setItems((current) => current.filter((item) => item.id !== id))
    setTotal((count) => count - 1)
    setOffset((count) => count - 1)
  }
  const insert = (item: T, at: number) => {
    setItems((current) => {
      const rest = current.filter(({ id }) => id !== item.id)
      return [...rest.slice(0, at), item, ...rest.slice(at)]
    })
    setTotal((count) => count + 1)
    setOffset((count) => count + 1)
  }
  return { items, total, remove, insert, loadOlder, more: loading ? 'loading' : error || (items.length < total ? 'idle' : 'done') }
}

const lost = () => !document.activeElement || document.activeElement === document.body || !!document.activeElement.closest('[data-sonner-toaster]')

// Focus for rows that leave or come back: a row that leaves while it holds focus hands it to the next row (the previous
// at the end, `fallback` when none is left); a row that comes back takes focus when focus was lost or in the list.
export function useRowFocus(list: RefObject<HTMLUListElement | null>, rows: { id: string }[], fallback: () => HTMLElement | null | undefined) {
  const shown = useRef(rows)
  shown.current = rows
  const target = useRef<string | null | undefined>(undefined)
  const row = (id: string) => list.current?.querySelector<HTMLElement>(`[data-board="${CSS.escape(id)}"]`)
  useLayoutEffect(() => {
    const id = target.current
    if (id === undefined) return
    target.current = undefined
    ;(id === null ? fallback() : row(id)?.querySelector<HTMLElement>('a, button'))?.focus()
  }, [rows])
  return {
    // `held`: the row's own control had focus, even if a dialog it opened has it now.
    leaving(id: string, held = false) {
      const at = shown.current.findIndex((item) => item.id === id)
      if (at >= 0 && (held || lost() || row(id)?.contains(document.activeElement))) target.current = (shown.current[at + 1] ?? shown.current[at - 1])?.id ?? null
      return at
    },
    arriving(id: string) {
      if (lost() || list.current?.contains(document.activeElement)) target.current = id
    },
  }
}

const day = 86_400_000
const purges = (iso: string) => {
  const days = Math.ceil((new Date(iso).getTime() - Date.now()) / day)
  return days <= 0 ? 'purges today' : `purges in ${days} ${days === 1 ? 'day' : 'days'}`
}

// /board?view=trash: boards moved to trash, newest first. Restore brings one back; delete permanently is final.
export function BoardTrash({ initial }: { initial: Page<TrashedBoard> }) {
  const navigate = useNavigate()
  const pages = usePages(initial, (offset) => listTrash(PAGE_SIZE, offset))
  const list = useRef<HTMLUListElement>(null)
  const close = useRef<HTMLAnchorElement>(null)
  const focus = useRowFocus(list, pages.items, () => close.current)
  const [busy, setBusy] = useState<string>()
  const [purging, setPurging] = useState<TrashedBoard>()
  const gone = (board: TrashedBoard, held = false) => {
    focus.leaving(board.id, held)
    pages.remove(board.id)
  }

  const restore = async (board: TrashedBoard) => {
    setBusy(board.id)
    try {
      await restoreBoard(board.id)
      gone(board)
      notice.success(`restored ${board.title}.`, { action: { label: 'open', run: () => void navigate(`/board/${encodeURIComponent(board.id)}`) } })
    } catch (error) {
      if (goneFromTrash(error)) {
        gone(board)
        notice.error(`${board.title} was already restored or deleted.`)
      } else notice.error(`could not restore ${board.title}. ${failure(error)}`)
    } finally {
      setBusy(undefined)
    }
  }

  return (
    <main className="boards-page page">
      <title>trash · board · neenmachine</title>
      <PageHeader title="board trash">
        <Link ref={close} className="button ghost" to="/board">close trash</Link>
      </PageHeader>
      <div className="boards-body">
        <section className="boards-list" aria-labelledby="trash-heading">
          <h2 id="trash-heading">in trash</h2>
          {pages.items.length === 0 ? (
            <div className="boards-empty"><p>trash is empty</p><p>boards you move to trash stay here for 30 days.</p></div>
          ) : (<>
            <p className="boards-note">boards in trash are deleted permanently after 30 days.</p>
            <ul ref={list}>
              {pages.items.map((board) => (
                <li key={board.id} data-board={board.id} className="board-trash-row">
                  <span className="board-trash-text">
                    <span className="board-row-title">{board.title}</span>
                    <span className="board-row-meta"><span>deleted <Ago iso={board.deleted_at} /></span><span>{purges(board.purge_at)}</span></span>
                  </span>
                  <span className="board-trash-actions">
                    <Button busy={busy === board.id} aria-label={`restore ${board.title}`} onClick={() => void restore(board)}>
                      {busy === board.id ? 'restoring…' : 'restore'}</Button>
                    <Button className="danger" aria-haspopup="dialog" aria-label={`delete ${board.title} permanently`}
                      disabled={busy === board.id} onClick={() => setPurging(board)}>delete permanently</Button>
                  </span>
                </li>
              ))}
            </ul>
          </>)}
          <ListRows value={() => list.current?.querySelectorAll<HTMLElement>('li > .board-trash-actions > button:first-child') ?? []}>
            <ListMore label="older boards" onLoad={() => void pages.loadOlder()} more={pages.more}>
              <span className="boards-count">{pages.items.length} of {pages.total}</span>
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
  const confirm = useRef<HTMLButtonElement>(null)
  // A failed delete keeps the dialog open; focus returns to its button once it is enabled again.
  useEffect(() => { if (error && !busy) confirm.current?.focus() }, [error, busy])
  return <Dialog open title={`delete ${board.title} permanently?`} intent="danger" busy={busy} onOpenChange={onClose}
    description="the board and its history are deleted. this cannot be undone.">
    {(cancel, complete) => <>
      {error && <p className="form-error" role="alert">{error}</p>}
      <div className="actions dialog-actions">{cancel}
        <button ref={confirm} type="button" className="button danger" disabled={busy} onClick={async (event) => {
          // The button is disabled while deleting; focus stays in the dialog, not on the page.
          event.currentTarget.closest<HTMLElement>('[role=dialog]')?.focus()
          setBusy(true)
          setError('')
          try {
            await purgeBoard(board.id)
            complete(() => onPurged(false))
          } catch (error) {
            if (goneFromTrash(error)) complete(() => onPurged(true))
            else setError(failure(error))
          } finally { setBusy(false) }
        }}>{busy ? 'deleting…' : 'delete permanently'}</button>
      </div>
    </>}
  </Dialog>
}
