import { type FormEvent, useEffect, useRef, useState } from 'react'
import { type LoaderFunctionArgs, useLoaderData, useNavigate } from 'react-router'
import { Ago } from '../Time'
import { Button, Input, ListRow, PageHeader } from '../ui'
import { createBoard, listBoards } from './boardApi'
import './boards.css'

const PAGE_SIZE = 50

export const loader = ({ request }: LoaderFunctionArgs) => listBoards(PAGE_SIZE, 0, request.signal)

export function Component() {
  const initial = useLoaderData<typeof loader>()
  const navigate = useNavigate()
  const [boards, setBoards] = useState(initial.items)
  const [total, setTotal] = useState(initial.total)
  const [offset, setOffset] = useState(initial.offset + initial.items.length)
  const [title, setTitle] = useState('')
  const [creating, setCreating] = useState(false)
  const [createError, setCreateError] = useState('')
  const [loadingOlder, setLoadingOlder] = useState(false)
  const [olderError, setOlderError] = useState('')
  const createErrorRef = useRef<HTMLParagraphElement>(null)
  const olderButton = useRef<HTMLButtonElement>(null)
  const list = useRef<HTMLUListElement>(null)
  // The count shown before an older page loaded: focus then moves from the button to the first new board, as in ListMore.
  const resume = useRef<number | null>(null)

  useEffect(() => {
    if (createError) createErrorRef.current?.focus()
  }, [createError])
  useEffect(() => {
    const shown = resume.current
    resume.current = null
    const active = document.activeElement
    if (shown !== null && (active === olderButton.current || active === document.body)) list.current?.querySelectorAll('a')[shown]?.focus()
  }, [boards])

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

  async function loadOlder() {
    if (loadingOlder) return
    setLoadingOlder(true)
    setOlderError('')
    try {
      const page = await listBoards(PAGE_SIZE, offset)
      resume.current = boards.length
      setBoards((current) => {
        const ids = new Set(current.map((board) => board.id))
        return [...current, ...page.items.filter((board) => !ids.has(board.id))]
      })
      setOffset(page.offset + page.items.length)
      setTotal(page.total)
    } catch (error) {
      setOlderError(error instanceof Error ? error.message : 'could not load older boards')
    } finally {
      setLoadingOlder(false)
    }
  }

  return (
    <main className="boards-page page">
      <PageHeader title="board" />
      <div className="boards-body">
        <form className="board-create" onSubmit={submit} aria-describedby={createError ? 'board-create-error' : undefined}>
          <label htmlFor="board-title">create a board</label>
          <div className="board-create-controls">
            <Input id="board-title" name="title" autoComplete="off" maxLength={200} required value={title}
              aria-invalid={createError ? true : undefined} onChange={(event) => setTitle(event.target.value)} />
            <Button className="primary" type="submit" disabled={creating}>{creating ? 'creating…' : 'create board'}</Button>
          </div>
          {createError && <p id="board-create-error" className="boards-error" role="alert" tabIndex={-1} ref={createErrorRef}>{createError}</p>}
        </form>

        <section className="boards-list" aria-labelledby="boards-heading">
          <h2 id="boards-heading">your boards</h2>
          {boards.length === 0 ? (
            <p className="boards-empty">create a board to sketch with an agent</p>
          ) : (
            <ul ref={list}>
              {boards.map((board) => (
                <li key={board.id}>
                  <ListRow to={`/board/${encodeURIComponent(board.id)}`}>
                    <span className="board-row-title">{board.title}</span>
                    <span className="board-row-meta"><span>revision {board.revision}</span><Ago iso={board.updated_at} /></span>
                  </ListRow>
                </li>
              ))}
            </ul>
          )}
          {boards.length < total && <div className="boards-older">
            <Button ref={olderButton} onClick={loadOlder} busy={loadingOlder}>{loadingOlder ? 'loading…' : 'older boards'}</Button>
            <span>{boards.length} of {total}</span>
          </div>}
          {olderError && <p className="boards-error" role="alert">{olderError} try loading older boards again.</p>}
        </section>
      </div>
    </main>
  )
}
