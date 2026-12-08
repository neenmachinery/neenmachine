import { type KeyboardEvent as KeyEvent, type MouseEvent, useLayoutEffect, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import { store } from '../storage'
import { choiceCheck, Glyph, Menu, Segmented, Select } from '../ui'
import { type FilterChoice, type PageFilters, visibleTags } from './pageFilters'

export const filterHeightKey = 'nm:pages:filter-height'

// One tab stop for the whole chip row; the arrow keys, Home and End move between its enabled chips.
function moveInRow(event: KeyEvent<HTMLElement>) {
  const chips = [...event.currentTarget.querySelectorAll<HTMLElement>('button:not(:disabled)')]
  const at = chips.indexOf(document.activeElement as HTMLElement)
  const to = ({ ArrowRight: at + 1, ArrowLeft: at - 1, Home: 0, End: chips.length - 1 } as Record<string, number>)[event.key]
  if (at < 0 || to === undefined) return
  event.preventDefault()
  chips[(to + chips.length) % chips.length].focus()
}

// The count keeps the width of its library-wide count, so a control never changes width while filters change.
const Count = ({ choice }: { choice: FilterChoice }) =>
  <span className="pages-chip-count" style={{ minWidth: `${choice.digits}ch` }}>{choice.count}</span>

const chevron = <svg className="pages-more-caret" viewBox="0 0 16 16" width="12" height="12" aria-hidden="true">
  <path d="M4.5 6.5 8 10l3.5-3.5" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" /></svg>

// What the row's width holds, from library-wide sizes only (labels, count widths, tags), never from the selection or
// the query, so a click or a keystroke cannot switch it. `room` is how many tag chips fit; `narrow` is true when the
// kind switch does not fit on one line, or not even one chip and `more` do.
function measure(row: HTMLElement, overflow: boolean) {
  const width = row.clientWidth
  const wide = row.querySelector<HTMLElement>('.pages-filters-wide')!
  const kinds = wide.querySelector<HTMLElement>('.segmented')?.offsetWidth ?? 0
  const tags = wide.querySelector<HTMLElement>('.pages-chips')
  if (!tags) return { narrow: kinds > width, room: visibleTags }
  const style = getComputedStyle(tags)
  const gap = parseFloat(style.columnGap), inset = parseFloat(style.marginLeft) + parseFloat(style.marginRight)
  const chips = [...tags.querySelectorAll<HTMLElement>('[data-tag]')].map(chip => chip.offsetWidth)
  const more = tags.querySelector<HTMLElement>('.pages-more')!.offsetWidth
  // One line of tags: the first `count` chips, then `more` when any tag is left over.
  const line = (count: number) => {
    const items = [...chips.slice(0, count), ...(count < chips.length || overflow ? [more] : [])]
    return items.reduce((sum, item) => sum + item, 0) + gap * Math.max(items.length - 1, 0) + inset
  }
  const all = chips.length
  if ((kinds ? kinds + parseFloat(getComputedStyle(wide).columnGap) : 0) + line(all) <= width) return { narrow: false, room: visibleTags }
  let room = all
  while (room > 0 && line(room) > width) room--
  return { narrow: kinds > width || line(Math.min(1, all)) > width, room }
}

// The library's kind and tag filters, drawn from `pageFilters`. A wide toolbar shows the kind switch, then the tag
// chips that fit on one line and a `more` menu; when the kind switch does not fit, two fixed menus show instead. The
// choice follows the measured width (`measure`), decided before paint, so nothing scrolls sideways, nothing is cut,
// and no control moves under the pointer.
export function PageFilterRow({ filters, onFilter, onRoom }: {
  filters: PageFilters; onFilter: (changes: { kind?: string; tag?: string }) => void; onRoom: (room: number) => void
}) {
  const row = useRef<HTMLDivElement>(null)
  const [narrow, setNarrow] = useState(false)
  const [rove, setRove] = useState('')
  const { kind, tag, kinds, chips, more, hidden, spare, overflow, tagMenu } = filters
  const shown = kinds.length > 0 || tagMenu.length > 0
  // Library-wide sizes: a change here (a new page, a new tag) measures again.
  const shape = [...kinds, ...chips, ...spare].map(choice => `${choice.value}:${choice.digits}`).join()

  // Measure before the first paint, then again on each resize. The row's height is also kept for the next visit's
  // loading placeholder (pages.tsx), so the shelf does not jump.
  useLayoutEffect(() => {
    const element = row.current
    if (!element) {
      store(filterHeightKey, '0')
      return
    }
    const fit = () => {
      const next = measure(element, overflow)
      setNarrow(next.narrow)
      onRoom(next.room)
    }
    fit()
    // Chromium on a phone lays the row out once more while the page unloads, at a size that is not the next visit's.
    let leaving = false
    const leave = () => { leaving = true }
    const stay = () => { leaving = false }
    const keep = new ResizeObserver(() => {
      flushSync(fit)
      if (!leaving) store(filterHeightKey, String(element.offsetHeight))
    })
    keep.observe(element)
    addEventListener('beforeunload', leave)
    addEventListener('pageshow', stay)
    return () => {
      keep.disconnect()
      removeEventListener('beforeunload', leave)
      removeEventListener('pageshow', stay)
    }
    }, [shown, shape, overflow, onRoom])
  if (!shown) return null

  // The chip toolbar is one tab stop that remembers the chip last focused.
  const enabled = chips.filter(chip => !chip.disabled).map(chip => chip.value)
  const tabStop = enabled.includes(rove) ? rove : enabled[0]
  // A second click on the checked kind clears it, like a second click on a tag chip. (A radio fires no change then.)
  const kindAgain = (event: MouseEvent<HTMLElement>) => {
    const input = event.target as HTMLInputElement
    if (kind && input.name === 'pages-kind' && input.value === kind) onFilter({ kind: '' })
  }
  const tagged = chips.length > 0 || more.length > 0 || spare.length > 0

  return <div ref={row} className="pages-filter-row" data-narrow={narrow ? '' : undefined}>
    <div className="pages-filters-wide" onClick={kindAgain}>
      {kinds.length > 0 && <Segmented label="filter by kind" name="pages-kind" value={kind as string} onChange={value => onFilter({ kind: value })}
        options={kinds.map(choice => ({ value: choice.value, disabled: choice.disabled,
          label: <>{choice.value ? <><Glyph name={choice.value} />{choice.value}</> : 'all kinds'}<Count choice={choice} /></> }))} />}
      {tagged && <div className="pages-chips" role="toolbar" aria-label="filter by tag" onKeyDown={moveInRow}>
        {chips.map(chip => <button key={chip.value} type="button" className="pages-chip" data-tag aria-pressed={chip.active} disabled={chip.disabled}
          tabIndex={chip.value === tabStop ? 0 : -1} onFocus={() => setRove(chip.value)} onClick={() => onFilter({ tag: chip.next })}>
          {chip.value}<Count choice={chip} /></button>)}
        {/* Tags without room for a chip, drawn hidden so `measure` knows their width. */}
        {spare.map(chip => <span key={chip.value} className="pages-chip" data-tag data-measure aria-hidden="true">{chip.value}<Count choice={chip} /></span>)}
        {/* One fixed width: an active tag from the menu or a link shows here, in place, instead of adding a chip. */}
        {more.length > 0 ? <Menu label="more tags" trigger={<button type="button" className="pages-chip pages-more" data-active={hidden ? '' : undefined}
          aria-label={hidden ? `more tags: ${hidden.value} selected` : `${more.length} more tags`} title={hidden ? `more tags: ${hidden.value}` : undefined}>
          <span className="pages-more-label">{hidden ? hidden.value : `${more.length} more tags`}</span>{hidden && <Count choice={hidden} />}{chevron}</button>}>
          {more.map(entry => <button key={entry.value} type="button" aria-current={entry.active || undefined} disabled={entry.disabled} onClick={() => onFilter({ tag: entry.next })}>
            <span className="choice-check">{choiceCheck}</span>{entry.value}<Count choice={entry} /></button>)}
        </Menu> : <span className="pages-chip pages-more" data-measure aria-hidden="true" />}
      </div>}
    </div>
    {narrow && <div className="pages-filters-narrow">
      {kinds.length > 0 && <span className="pages-filter-select" data-active={kind ? '' : undefined}>
        <Select label="kind" value={kind} onValueChange={value => onFilter({ kind: value })} options={kinds.map(choice => ({
          value: choice.value, label: choice.value || 'all kinds', hint: String(choice.count), disabled: choice.disabled,
          icon: choice.value ? <Glyph name={choice.value} /> : undefined }))} />
      </span>}
      {tagMenu.length > 0 && <span className="pages-filter-select" data-active={tag ? '' : undefined}>
        <Select label="tags" value={tag} onValueChange={value => onFilter({ tag: value })} options={tagMenu.map(choice => ({
          value: choice.value, label: choice.value || 'all tags', hint: String(choice.count), disabled: choice.disabled }))} />
      </span>}
    </div>}
  </div>
}
