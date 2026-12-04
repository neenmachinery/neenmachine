// 50,000 grouped rows of two heights for check/list-detail-virtual.mjs.
import { useState } from 'react'
import { createRoot } from 'react-dom/client'
import { createBrowserRouter, Link, useSearchParams } from 'react-router'
import { RouterProvider } from 'react-router/dom'
import { ListDetail } from '../src/ListDetail'
import '../src/style.css'
import '../src/primitives.css'

type Item = { id: string }
const rows = (first: number, count: number): Item[] => Array.from({ length: count }, (_, index) => ({ id: String(first + index) }))
// 97 rows a group, as in the slice 7 fixture; rows put in front get groups below 0.
const day = ({ id }: Item) => `day ${Math.floor((Number(id) - 1) / 97)}`
const declared = window as unknown as { prepend: (count: number) => void }

function Harness() {
  const [params] = useSearchParams()
  const [items, setItems] = useState(() => rows(1, 50_000))
  declared.prepend = (count) => setItems((old) => [...rows(Number(old[0].id) - count, count), ...old])
  if (params.has('away')) return <main><h1>away from row {params.get('away')}</h1><Link to="/check/list-detail-harness.html">list</Link></main>
  return <div className="harness">
    <ListDetail items={items} group={day} backLabel="back to list" meta={() => null} panel={(id) => <h2>detail {id}</h2>}
      href={({ id }) => `/check/list-detail-harness.html?away=${id}`}
      title={({ id }) => <span className="row-title">row {id}{Number(id) % 2 ? null : <><br />a second line makes this row taller</>}</span>} />
  </div>
}

// The app's router kind (a data router), so navigation updates commit as they do in the app.
const router = createBrowserRouter([{ path: '/check/list-detail-harness.html', element: <Harness /> }])
createRoot(document.getElementById('root')!).render(<RouterProvider router={router} />)
