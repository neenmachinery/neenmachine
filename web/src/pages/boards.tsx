import { type FormEvent, useEffect, useRef, useState } from 'react'
import { Link, type LoaderFunctionArgs, useLoaderData, useNavigate } from 'react-router'
import { ListMore, ListRows } from '../ListDetail'
import { Ago } from '../Time'
import { Button, Glyph, IconButton, Input, ListRow, PageHeader } from '../ui'
import { type BoardSummary, createBoard, listBoards, listTrash } from './boardApi'
import { BoardTrash, moveBoardToTrash, PAGE_SIZE, type Page, usePages, useRowFocus } from './boardTrash'
import './boards.css'

export const loader = ({ request }: LoaderFunctionArgs) => new URL(request.url).searchParams.get('view') === 'trash'
  ? listTrash(PAGE_SIZE, 0, request.signal).then((page) => ({ view: 'trash' as const, page }))
  : listBoards(PAGE_SIZE, 0, request.signal).then((page) => ({ view: 'boards' as const, page }))

export function Component() {
  const data = useLoaderData<typeof loader>()
  return data.view === 'trash' ? <BoardTrash initial={data.page} /> : <Boards initial={data.page} />
}

function Boards({ initial }: { initial: Page<BoardSummary> }) {
  const navigate = useNavigate()
  const pages = usePages(initial, (offset) => listBoards(PAGE_SIZE, offset))
  const [title, setTitle] = useState('')
  const [creating, setCreating] = useState(false)
  const [createError, setCreateError] = useState('')
  const [trashing, setTrashing] = useState<ReadonlySet<string>>(new Set())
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
    await moveBoardToTrash(board, () => {
      at = focus.leaving(board.id)
      pages.remove(board.id)
    }, (restored) => {
      focus.arriving(restored.id)
      pages.insert(restored, at)
    })
    setTrashing((current) => { const next = new Set(current); next.delete(board.id); return next })
  }

  return (
    <main className="boards-page page">
      <title>board · neenmachine</title>
      <PageHeader title="board">
        <Link className="button ghost" to="/board?view=trash"><Glyph name="trash" />trash</Link>
      </PageHeader>
      <div className="boards-body">
        <form className="board-create" onSubmit={submit} aria-describedby={createError ? 'board-create-error' : undefined}>
          <label htmlFor="board-title">create a board</label>
          <div className="board-create-controls">
            <Input ref={titleInput} id="board-title" name="title" autoComplete="off" maxLength={200} required value={title}
              aria-invalid={createError ? true : undefined} onChange={(event) => setTitle(event.target.value)} />
            <Button className="primary" type="submit" disabled={creating}>{creating ? 'creating…' : 'create board'}</Button>
          </div>
          {createError && <p id="board-create-error" className="boards-error" role="alert" tabIndex={-1} ref={createErrorRef}>{createError}</p>}
        </form>

        <section className="boards-list" aria-labelledby="boards-heading">
          <h2 id="boards-heading">your boards</h2>
          {pages.items.length === 0 ? (
            <p className="boards-empty">create a board to sketch with an agent</p>
          ) : (
            <ul ref={list}>
              {pages.items.map((board) => (
                <li key={board.id} data-board={board.id}>
                  <ListRow to={`/board/${encodeURIComponent(board.id)}`}>
                    <span className="board-row-title">{board.title}</span>
                    <span className="board-row-meta"><span>revision {board.revision}</span><Ago iso={board.updated_at} /></span>
                  </ListRow>
                  <IconButton className="board-row-trash" aria-label={`move ${board.title} to trash`} title="move to trash"
                    aria-disabled={trashing.has(board.id) || undefined} onClick={() => { if (!trashing.has(board.id)) void trash(board) }}>
                    <Glyph name="trash" />
                  </IconButton>
                </li>
              ))}
            </ul>
          )}
          <ListRows value={() => list.current?.querySelectorAll('a') ?? []}>
            <ListMore label="older boards" onLoad={() => void pages.loadOlder()} more={pages.more}>
              <span className="boards-count">{pages.items.length} of {pages.total}</span>
            </ListMore>
          </ListRows>
        </section>
      </div>
    </main>
  )
}
