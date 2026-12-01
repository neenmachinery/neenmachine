import { type ReactNode, useEffect, useRef } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router'

const phone = '(max-width: 700px)'

// A list column with a preview panel beside it; on a phone the panel is a full-screen sheet.
// The selected row is `?id=` in the URL, next to the page's own params. Opening a row with a
// click adds a history entry; keyboard moves and closing replace it, so history is not flooded.
// Keys: up/down or j/k move, enter opens the row's href, escape closes the panel.
// With `group`, consecutive rows with the same group name sit under one heading.
export function ListDetail<T extends { id: string }>({ items, title, meta, panel, href, hint, group }: {
  items: T[]
  title: (item: T) => ReactNode
  meta: (item: T) => ReactNode
  // The item is undefined when `?id=` is not in the loaded rows (a later page, or deleted).
  panel: (id: string, item: T | undefined) => ReactNode
  // Enter opens this: an app path in place, or an http(s) URL in a new tab. null does nothing.
  href: (item: T) => string | null
  hint: ReactNode
  group?: (item: T) => string
}) {
  const [params, setParams] = useSearchParams()
  const navigate = useNavigate()
  const selected = params.get('id')
  // Fast or repeated keys arrive before the URL change renders: move from the last chosen row.
  const chosen = useRef(selected)
  chosen.current = selected
  const list = useRef<HTMLDivElement>(null)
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

  // Keep the selected row in view; on a phone, move focus into the sheet that now covers the list,
  // and back to the row when the sheet closes (close, escape or browser back).
  const shown = useRef(selected)
  useEffect(() => {
    const previous = shown.current
    shown.current = selected
    if (selected) row(selected)?.scrollIntoView({ block: 'nearest' })
    if (!window.matchMedia(phone).matches) return
    if (selected) close.current?.focus({ preventScroll: true })
    else if (previous) row(previous)?.focus()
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
        const to = href(items[index])
        if (!to) return
        event.preventDefault()
        if (/^https?:/.test(to)) window.open(to, '_blank', 'noopener,noreferrer')
        else navigate(to, { viewTransition: true })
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

  const groups: [string, T[]][] = []
  for (const item of items) {
    const name = group?.(item) ?? ''
    if (groups.length && groups[groups.length - 1][0] === name) groups[groups.length - 1][1].push(item)
    else groups.push([name, [item]])
  }

  return (
    <div className="list-detail">
      <div ref={list} className="list-column">
        {groups.map(([name, rows], index) => (
          <section key={index}>
            {group && <h2>{name}</h2>}
            <ul className="entries">
              {rows.map((item) => (
                <li key={item.id} className={item.id === selected ? 'selected' : undefined}>
                  <Link to={`?${withId(item.id)}`} preventScrollReset data-id={item.id} aria-current={item.id === selected || undefined}>{title(item)}</Link>
                  {meta(item)}
                </li>
              ))}
            </ul>
          </section>
        ))}
      </div>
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
