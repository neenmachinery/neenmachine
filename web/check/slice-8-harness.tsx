import { useState } from 'react'
import { createRoot } from 'react-dom/client'
import { createBrowserRouter } from 'react-router'
import { RouterProvider } from 'react-router/dom'
import { ListDetail } from '../src/ListDetail'
import { attachRouter } from '../src/urlParams'
import { Button } from '../src/ui'
import '../src/style.css'
import '../src/primitives.css'

const loaded = Array.from({ length: 80 }, (_, index) => ({ id: String(index + 1) }))
const matchingCount = 50_000
const props = {
  title: ({ id }: { id: string }) => <span className="row-title">row {id}</span>,
  meta: () => null,
  panel: (id: string) => <h2>detail {id}</h2>,
  href: ({ id }: { id: string }) => `#opened-${id}`,
  backLabel: 'back to list',
}

function Harness() {
  const [ids, setIds] = useState<ReadonlySet<string>>(new Set())
  const [applied, setApplied] = useState(0)
  const [view, setView] = useState(0)
  const [layer, setLayer] = useState<'menu' | 'dialog' | null>(null)
  const query = new URLSearchParams(location.search)
  const single = query.has('single')
  const items = view === 0 ? [...loaded, loaded[1]] : view === 1 ? loaded.filter(({ id }) => id !== '2') : [...loaded].reverse()
  return <main>
    <h1>synthetic list selection</h1>
    <Button onClick={() => setView((view + 1) % 3)}>change order</Button>{' '}
    <Button onClick={() => setLayer('menu')}>show menu fixture</Button>{' '}
    <Button onClick={() => setLayer('dialog')}>show dialog fixture</Button>
    {layer && <div role={layer} aria-label={`${layer} fixture`} aria-modal={layer === 'dialog' || undefined}>
      <Button autoFocus onKeyDown={(event) => {
        if (event.key === 'Escape') { event.preventDefault(); setLayer(null) }
      }}>fixture control</Button>
    </div>}
    <p>synthetic action received {applied}</p>
    {single ? <ListDetail {...props} items={loaded} /> :
      <ListDetail {...props} items={items} selectionMode="multiple" selectedIds={ids} onSelectedIdsChange={setIds}
        allMatching={query.has('loaded') ? undefined : {
          count: matchingCount,
          select: () => setIds(new Set(Array.from({ length: matchingCount }, (_, i) => String(i + 1)))),
        }}
        bulkActions={(selection) => <Button onClick={() => setApplied(selection.size)}>inspect count</Button>} />}
  </main>
}

const router = createBrowserRouter([{ path: '*', Component: Harness }])
attachRouter(router)
createRoot(document.getElementById('root')!).render(<RouterProvider router={router} />)
void navigator.serviceWorker.register('/sw.js')
