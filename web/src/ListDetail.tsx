import { type ReactNode, useEffect, useLayoutEffect, useRef } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router'
import { Icon } from './AppShell'

const phone = '(max-width: 700px)'

// A list of single-line rows. Selecting a row opens a peek panel beside it (the list takes the full
// width until then); on a phone the panel is a full-screen sheet.
// The selected row is `?id=` in the URL, next to the page's own params. Opening a row with a
// click adds a history entry; keyboard moves and closing replace it, so history is not flooded.
// Keys: up/down or j/k move, enter opens the row's href, escape closes the panel.
// The list is one tab stop (the selected row, else the first), so tab goes from the list to the panel.
// With `group`, consecutive rows with the same group name sit under one sticky heading.
// `children` follow the rows in the list column (load more, errors).
export function ListDetail<T extends { id: string }>({ items, title, meta, panel, href, link, group, children }: {
  items: T[]
  title: (item: T) => ReactNode
  meta: (item: T) => ReactNode
  // The item is undefined when `?id=` is not in the loaded rows (a later page, or deleted).
  panel: (id: string, item: T | undefined) => ReactNode
  // Enter opens this: an app path in place, or an http(s) URL in a new tab. null does nothing.
  href: (item: T) => string | null
  // Where a click on the row goes instead of selecting it (a folder opens). Keys still select it.
  link?: (item: T) => string | null
  group?: (item: T) => string
  children?: ReactNode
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

  // Keep the selected row in view; on a phone, move focus into the sheet that now covers the list.
  // When the panel closes (close, escape or browser back), focus returns to its row if focus was
  // in the sheet or the panel (it falls to the body when the panel goes away).
  const shown = useRef(selected)
  useEffect(() => {
    const previous = shown.current
    shown.current = selected
    const onPhone = window.matchMedia(phone).matches
    if (selected) {
      row(selected)?.scrollIntoView({ block: 'nearest' })
      if (onPhone) close.current?.focus({ preventScroll: true })
    } else if (previous && (onPhone || document.activeElement === document.body)) row(previous)?.focus()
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

  // Rows put in front of the loaded ones (a refresh) push the old first row down: scroll by the same
  // amount so the rows on screen stay still. At the top, the new rows simply show.
  const first = useRef<{ id: string; at: number }>(null)
  useLayoutEffect(() => {
    const column = list.current
    if (!column) return
    const at = (id: string) => {
      const link = row(id)
      return link && link.getBoundingClientRect().top - column.getBoundingClientRect().top + column.scrollTop
    }
    const previous = first.current
    const moved = previous && column.scrollTop > 0 ? (at(previous.id) ?? previous.at) - previous.at : 0
    if (moved > 0) column.scrollTop += moved
    first.current = items.length ? { id: items[0].id, at: at(items[0].id) ?? 0 } : null
  }, [items])

  const tabbable = items.some(({ id }) => id === selected) ? selected : items[0]?.id
  const groups: [string, T[]][] = []
  for (const item of items) {
    const name = group?.(item) ?? ''
    if (groups.length && groups[groups.length - 1][0] === name) groups[groups.length - 1][1].push(item)
    else groups.push([name, [item]])
  }

  return (
    <div className={selected ? 'list-detail open' : 'list-detail'}>
      <div ref={list} className="list-column">
        {groups.map(([name, rows], index) => (
          <section key={index}>
            {group && <h2 className="group-label">{name}</h2>}
            <ul className="rows">
              {rows.map((item) => (
                <li key={item.id} className={item.id === selected ? 'row selected' : 'row'}>
                  <Link to={link?.(item) ?? `?${withId(item.id)}`} preventScrollReset data-id={item.id} tabIndex={item.id === tabbable ? 0 : -1} aria-current={item.id === selected || undefined}>{title(item)}</Link>
                  {meta(item)}
                </li>
              ))}
            </ul>
          </section>
        ))}
        {children}
      </div>
      {selected && (
        <section ref={side} className="detail-panel" aria-label="preview">
          <div className="panel-bar">
            <button ref={close} type="button" className="icon-button" aria-label="close preview" title="close (esc)"
              onClick={() => replace(null)}>
              <Icon name="close" />
            </button>
          </div>
          <div className="panel-body">{panel(selected, items.find(({ id }) => id === selected))}</div>
        </section>
      )}
    </div>
  )
}
