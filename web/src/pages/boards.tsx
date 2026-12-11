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
      <div className="box-border w-full max-w-[44rem] px-gutter pt-[24px] pb-[64px] [@media(width<=480px)]:pt-[16px]">
        <form className="grid gap-[6px] border-b [border-bottom-style:solid] border-line-soft pb-[24px]" onSubmit={submit} aria-describedby={createError ? 'board-create-error' : undefined}>
          <label htmlFor="board-title">create a board</label>
          <div className="flex min-w-0 gap-[8px] [@media(width<=480px)]:flex-col [@media(width<=480px)]:items-stretch">
            <Input className="min-w-0 flex-1" ref={titleInput} id="board-title" name="title" autoComplete="off" maxLength={200} required value={title}
              aria-invalid={createError ? true : undefined} onChange={(event) => setTitle(event.target.value)} />
            <Button className="primary flex-none" type="submit" busy={creating}>{creating ? 'creating…' : 'create board'}</Button>
          </div>
          {createError && <p id="board-create-error" className="m-0 mt-[2px] text-[12px] text-danger wrap-anywhere" role="alert" tabIndex={-1} ref={createErrorRef}>{createError}</p>}
        </form>

        <section className="[&>.list-note]:mt-[12px] [&>.list-note]:p-0" aria-labelledby="boards-heading">
          <h2 className="mx-[8px] mt-[24px] mb-[8px] text-[13px]/[18px]" id="boards-heading">your boards</h2>
          {pages.total === 0 ? (
            <p className="m-0 border-y [border-block-style:solid] border-line-soft px-[8px] py-[16px] text-muted">create a board to sketch with an agent</p>
          ) : (
            <ul ref={list} className="m-0 list-none border-t [border-top-style:solid] border-line-soft p-0">
              {pages.items.map((board) => (
                <li key={board.id} data-board={board.id} className="group/board flex items-center gap-[4px] border-b [border-bottom-style:solid] border-line-soft">
                  <ListRow className="flex min-w-0 flex-1 items-center justify-between gap-[16px] text-fg no-underline [@media(hover:hover)_and_(pointer:fine)]:hover:bg-hover [@media(width<=480px)]:flex-col [@media(width<=480px)]:items-start [@media(width<=480px)]:gap-[2px]" to={`/board/${encodeURIComponent(board.id)}`}>
                    <span className="min-w-0 truncate [@media(width<=480px)]:w-full [@media(width<=480px)]:whitespace-normal [@media(width<=480px)]:wrap-anywhere">{board.title}</span>
                    <span className="flex flex-none gap-[12px] whitespace-nowrap font-mono text-[12px]/[18px] text-muted [@media(width<=480px)]:w-full [@media(width<=480px)]:gap-[8px] [@media(width<=480px)]:justify-between"><span>revision {board.revision}</span><Ago iso={board.updated_at} /></span>
                  </ListRow>
                  <IconButton ref={actsOnOnePress} className="flex-none [@media(hover:hover)_and_(pointer:fine)]:group-not-hover/board:group-not-focus-within/board:opacity-0" aria-label={`move ${board.title} to trash`} title="move to trash"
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
