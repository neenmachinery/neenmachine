import { type FormEvent, useEffect, useRef, useState } from 'react'
import { Link, type LoaderFunctionArgs, useLoaderData, useNavigate } from 'react-router'
import { ListMore, ListRows } from '../ListDetail'
import { actsOnOnePress } from '../onePress'
import { Ago } from '../Time'
import { buttonStyle, Button, Glyph, IconButton, Input, ListRow, RouteActions } from '../ui'
import { createBoard, listBoards, type BoardSummary } from './boardApi'
import { boardTrashPath, moveBoardToTrash, PAGE_SIZE, usePages, useRowFocus } from './boardTrash'

export const loader = ({ request }: LoaderFunctionArgs) => listBoards(PAGE_SIZE, 0, request.signal)

export function Component() {
  const navigate = useNavigate()
  const pages = usePages(useLoaderData<typeof loader>(), (offset) => listBoards(PAGE_SIZE, offset))
  const [title, setTitle] = useState('')
  const [creating, setCreating] = useState(false)
  const [createError, setCreateError] = useState('')
  const [trashing, setTrashing] = useState<ReadonlySet<string>>(new Set())
  // The board whose last move to trash failed.
  const [trashFailed, setTrashFailed] = useState<string>()
  const createErrorRef = useRef<HTMLParagraphElement>(null)
  const titleInput = useRef<HTMLInputElement>(null)
  const list = useRef<HTMLUListElement>(null)
  const focus = useRowFocus(list, pages.items, () => titleInput.current)

  useEffect(() => {
    if (createError) createErrorRef.current?.focus()
  }, [createError])

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (creating) return
    setCreating(true)
    setCreateError('')
    try {
      const board = await createBoard(title)
      navigate(`/board/${encodeURIComponent(board.id)}`)
    } catch (error) {
      const message = error instanceof Error ? error.message : 'could not create the board'
      setCreateError(`${message} edit the title or try again.`)
      setCreating(false)
    }
  }

  async function trash(board: BoardSummary) {
    setTrashing((current) => new Set(current).add(board.id))
    let at = 0
    const moved = await moveBoardToTrash(board, () => {
      at = focus.leaving(board.id)
      pages.remove(board.id)
    }, (restored) => {
      focus.arriving(restored.id)
      pages.insert(restored, at)
    })
    setTrashFailed(moved ? undefined : board.id)
    setTrashing((current) => { const next = new Set(current); next.delete(board.id); return next })
  }

  return (
    <main className="page max-w-none p-0">
      <title>board · neenmachine</title>
      <RouteActions title="board">
        <Link data-primitive="" data-ui="button" className={`${buttonStyle} button ghost min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`} to={boardTrashPath}><Glyph name="trash" />trash</Link>
      </RouteActions>
      <div className="box-border w-full max-w-[44rem] px-gutter pt-4 pb-16 [@media(width<=480px)]:pt-3">
        <form className="grid gap-1.5 border-b border-line-soft pb-6" onSubmit={submit} aria-describedby={createError ? 'board-create-error' : undefined}>
          <label className="text-muted" htmlFor="board-title">create a board</label>
          <p id="board-title-help" className="m-0 text-muted">name it to open a shared canvas for sketching with an agent.</p>
          <div className="flex min-w-0 items-center gap-3 [@media(width<=480px)]:flex-col [@media(width<=480px)]:items-stretch">
            <Input className="min-w-0 flex-1 pl-0 pr-2" ref={titleInput} id="board-title" name="title" placeholder="board title…" autoComplete="off" maxLength={200} required value={title}
              aria-describedby={createError ? 'board-title-help board-create-error' : 'board-title-help'}
              aria-invalid={createError ? true : undefined} onChange={(event) => setTitle(event.target.value)} />
            <Button className="primary flex-none" type="submit" busy={creating}>{creating ? 'creating…' : 'create board'}</Button>
          </div>
          {createError && <p id="board-create-error" className="m-0 mt-[2px] text-[12px] text-danger wrap-anywhere" role="alert" tabIndex={-1} ref={createErrorRef}>{createError}</p>}
        </form>

        <section className="[&>.list-note]:mt-3 [&>.list-note]:p-0" aria-labelledby="boards-heading">
          <h2 className="mx-0 mt-7 mb-2 font-mono text-[12px]/[18px] text-muted" id="boards-heading">your boards</h2>
          {pages.total === 0 ? (
            <p className="m-0 py-4 text-muted">no boards yet.</p>
          ) : (
            <ul ref={list} className="-mx-2 m-0 list-none p-0">
              {pages.items.map((board) => (
                <li key={board.id} data-board={board.id} className="group/board flex items-center gap-1">
                  <ListRow className="flex min-w-0 flex-1 items-center justify-between gap-4 text-fg no-underline [@media(width<=480px)]:flex-col [@media(width<=480px)]:items-start [@media(width<=480px)]:gap-0.5 [@media(width<=480px)]:py-2" to={`/board/${encodeURIComponent(board.id)}`}>
                    <span className="min-w-0 truncate [@media(width<=480px)]:w-full [@media(width<=480px)]:whitespace-normal [@media(width<=480px)]:wrap-anywhere">{board.title}</span>
                    <span className="flex flex-none items-baseline gap-3 whitespace-nowrap font-mono text-[12px]/[18px] text-muted [@media(width<=480px)]:w-full [@media(width<=480px)]:justify-between"><span>revision {board.revision}</span><Ago iso={board.updated_at} /></span>
                  </ListRow>
                  <IconButton ref={actsOnOnePress} className="flex-none [@media(hover:hover)_and_(pointer:fine)]:opacity-0 [@media(hover:hover)_and_(pointer:fine)]:group-hover/board:opacity-100 [@media(hover:hover)_and_(pointer:fine)]:group-focus-within/board:opacity-100" aria-label={`move ${board.title} to trash`} title="move to trash"
                    aria-disabled={trashing.has(board.id) || undefined} failed={trashFailed === board.id} onClick={() => { if (!trashing.has(board.id)) void trash(board) }}>
                    <Glyph name="trash" />
                  </IconButton>
                </li>
              ))}
            </ul>
          )}
          <ListRows value={() => list.current?.querySelectorAll('a') ?? []}>
            <ListMore label="older boards" onLoad={() => void pages.loadOlder()} more={pages.more}>
              <span className="font-mono text-[12px]/[18px] tabular-nums text-muted">{pages.items.length} of {pages.total}</span>
            </ListMore>
          </ListRows>
        </section>
      </div>
    </main>
  )
}
