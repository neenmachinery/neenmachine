import { type ReactNode, useEffect, useRef } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router'

const phone = '(max-width: 700px)'

// A list column with a preview panel beside it; on a phone the panel is a full-screen sheet.
// The selected row is `?id=` in the URL, next to the page's own params. Opening a row with a
// click adds a history entry; keyboard moves and closing replace it, so history is not flooded.
// Keys: up/down or j/k move, enter opens the full page, escape closes the panel.
export function ListDetail<T extends { id: string }>({ items, title, meta, panel, href, hint }: {
  items: T[]
  title: (item: T) => ReactNode
  meta: (item: T) => ReactNode
  // The item is undefined when `?id=` is not in the loaded rows (a later page, or deleted).
  panel: (id: string, item: T | undefined) => ReactNode
  href: (item: T) => string
  hint: ReactNode
}) {
  const [params, setParams] = useSearchParams()
  const navigate = useNavigate()
  const selected = params.get('id')
  // Fast or repeated keys arrive before the URL change renders: move from the last chosen row.
  const chosen = useRef(selected)
  chosen.current = selected
  const list = useRef<HTMLUListElement>(null)
  const side = useRef<HTMLElement>(null)
  const close = useRef<HTMLButtonElement>(null)

  const withId = (id: string | null) => {
    const next = new URLSearchParams(params)
    if (id) next.set('id', id)
    else next.delete('id')
    return next
  }
  const replace = (id: string | null) => setParams(withId(id), { replace: true, preventScrollReset: true })
  const row = (id: string) => list.current?.querySelector<HTMLAnchorElement>(`a[data-id="${CSS.escape(id)}"]`)

  // Keep the selected row in view; on a phone, move focus into the sheet that now covers the list.
  useEffect(() => {
    if (!selected) return
    row(selected)?.scrollIntoView({ block: 'nearest' })
    if (window.matchMedia(phone).matches) close.current?.focus({ preventScroll: true })
  }, [selected])

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey) return
      const target = event.target as HTMLElement
      if (target.closest('input, textarea, select, [contenteditable=true]')) return
      if (event.key === 'Escape') {
        if (!chosen.current) return
        event.preventDefault()
        chosen.current = null
        replace(null)
        return
      }
      // Media controls, scrollable text and buttons in the panel keep their own keys.
      if (side.current?.contains(target)) return
      const index = items.findIndex(({ id }) => id === chosen.current)
      if (event.key === 'Enter') {
        const link = target.closest('a, button')
        // Enter on another row's link selects it, as a click would.
        if (index < 0 || (link && !(link instanceof HTMLAnchorElement && link.dataset.id === chosen.current))) return
        event.preventDefault()
        navigate(href(items[index]), { viewTransition: true })
        return
      }
      const step = { ArrowDown: 1, j: 1, ArrowUp: -1, k: -1 }[event.key]
      if (!step || items.length === 0) return
      event.preventDefault()
      const next = items[index < 0 ? 0 : Math.min(Math.max(index + step, 0), items.length - 1)]
      chosen.current = next.id
      replace(next.id)
      // Focus follows the selection when it was on a row, so enter opens what is shown.
      if (list.current?.contains(document.activeElement)) row(next.id)?.focus({ preventScroll: true })
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  })

  return (
    <div className="list-detail">
      <ul className="entries" ref={list}>
        {items.map((item) => (
          <li key={item.id} className={item.id === selected ? 'selected' : undefined}>
            <Link to={`?${withId(item.id)}`} preventScrollReset data-id={item.id} aria-current={item.id === selected || undefined}>{title(item)}</Link>
            {meta(item)}
          </li>
        ))}
      </ul>
      <section ref={side} className={selected ? 'detail-panel open' : 'detail-panel'} aria-label="preview">
        {selected ? (
          <>
            <button ref={close} type="button" className="text-action panel-close" aria-label="close preview"
              onClick={() => replace(null)}>
              <span className="phone-only">back</span><span className="wide-only">close</span>
            </button>
            {panel(selected, items.find(({ id }) => id === selected))}
          </>
        ) : <p className="muted">{hint}</p>}
      </section>
    </div>
  )
}
