import { type FormEvent, useEffect, useRef, useState } from 'react'
import { Link, type LoaderFunctionArgs, useLoaderData, useNavigate } from 'react-router'
import { ListMore, ListRows } from '../ListDetail'
import { actsOnOnePress } from '../onePress'
import { Ago } from '../Time'
import { buttonStyle, Button, Glyph, IconButton, NameField, ListRow, PageHeader } from '../ui'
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
  const titleInput = useRef<HTMLTextAreaElement>(null)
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
    <main className="mx-auto box-border flex w-full max-w-data flex-col px-[48px] pt-[76px] max-[900px]:px-5 max-[700px]:pt-[30px] pb-16">
      <title>board · neenmachine</title>
      <PageHeader title="Board" description="Create and open shared boards." action={
        <Button className="primary max-[700px]:min-h-target-coarse max-[700px]:px-2.5 max-[700px]:text-[12px]" form="board-create" type="submit" busy={creating}>{creating ? 'creating…' : 'create board'}</Button>
      } />
      <form id="board-create" className="mt-[43px] max-[700px]:mt-[25px] mb-5 grid max-w-[36rem] gap-1.5" onSubmit={submit} aria-describedby={createError ? 'board-create-error' : undefined}>
        <label className="font-mono text-[13px] text-fg" htmlFor="board-title">create a board</label>
        <NameField className="w-full bg-stripe px-3 max-[700px]:min-h-target-coarse max-[700px]:text-[16px]" ref={titleInput} id="board-title" name="title" placeholder="board title…" autoComplete="off" maxLength={200} required value={title}
          aria-describedby={createError ? 'board-title-help board-create-error' : 'board-title-help'}
          aria-invalid={createError ? true : undefined} onChange={(event) => setTitle(event.target.value)} />
        <p id="board-title-help" className="m-0 text-muted">name it to open a shared canvas for sketching with an agent.</p>
        {createError && <p id="board-create-error" className="m-0 mt-[2px] text-[12px] text-danger wrap-anywhere" role="alert" tabIndex={-1} ref={createErrorRef}>{createError}</p>}
      </form>

    <section className="[&>.list-note]:mt-3 [&>.list-note]:p-0" aria-labelledby="boards-heading">
      <div className="flex min-h-[50px] items-center justify-between gap-2 bg-toolbar px-4">
        <h2 className="m-0 flex items-center gap-2 font-mono text-[14px]/[20px] font-semibold" id="boards-heading">Boards <span className="font-normal text-[12px] text-muted tabular-nums">{pages.total}</span></h2>
        <Link data-primitive="" data-ui="button" className={`${buttonStyle} button ghost min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse max-[700px]:min-h-target-coarse max-[700px]:min-w-target-coarse`} to={boardTrashPath}><Glyph name="trash" />trash</Link>
      </div>
      {pages.total === 0 ? (
        <p className="m-0 py-4 text-muted">no boards yet.</p>
      ) : (
        <ul ref={list} className="m-0 list-none p-0">
          {pages.items.map((board) => (
            <li key={board.id} data-board={board.id} className="group/board flex items-center gap-1 odd:bg-stripe pr-1">
              <ListRow className="flex min-h-[47px] min-w-0 flex-1 items-center justify-between gap-4 px-4 py-2 text-fg no-underline [@media(width<=480px)]:flex-col [@media(width<=480px)]:items-start [@media(width<=480px)]:gap-0.5 [@media(width<=480px)]:py-2" to={`/board/${encodeURIComponent(board.id)}`}>
                <span className="min-w-0 wrap-anywhere font-sans text-[16px]/[1.35]">{board.title}</span>
                <span className="flex flex-none items-baseline gap-3 whitespace-nowrap font-mono text-[12px]/[18px] text-muted [@media(width<=480px)]:w-full [@media(width<=480px)]:justify-between"><span>revision {board.revision}</span><Ago iso={board.updated_at} /></span>
              </ListRow>
              <IconButton ref={actsOnOnePress} className="flex-none max-[700px]:min-h-target-coarse max-[700px]:min-w-target-coarse [@media(hover:hover)_and_(pointer:fine)]:opacity-0 [@media(hover:hover)_and_(pointer:fine)]:group-hover/board:opacity-100 [@media(hover:hover)_and_(pointer:fine)]:group-focus-within/board:opacity-100" aria-label={`move ${board.title} to trash`} title="move to trash"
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
    </main>
  )
}
