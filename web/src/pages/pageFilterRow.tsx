import { type KeyboardEvent as KeyEvent, type MouseEvent, useEffect, useRef, useState } from 'react'
import { store } from '../storage'
import { Glyph, Menu, Segmented, Select } from '../ui'
import type { FilterChoice, PageFilters } from './pageFilters'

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

// The library's kind and tag filters, drawn from `pageFilters`. A wide toolbar shows the kind switch, the tag chips
// and a `more` menu, wrapping onto a second line; a narrow one (CSS container query) shows two fixed menus instead,
// so nothing scrolls sideways and no control moves under the pointer.
export function PageFilterRow({ filters, onFilter }: { filters: PageFilters; onFilter: (changes: { kind?: string; tag?: string }) => void }) {
  const row = useRef<HTMLDivElement>(null)
  const [rove, setRove] = useState('')
  const { kind, tag, kinds, chips, more, hidden, tagMenu } = filters
  const shown = kinds.length > 0 || tagMenu.length > 0

  // The row's height is kept for the next visit's loading placeholder (pages.tsx), so the shelf does not jump.
  useEffect(() => {
    const element = row.current
    if (!element) {
      store(filterHeightKey, '0')
      return
    }
    const keep = new ResizeObserver(() => store(filterHeightKey, String(element.offsetHeight)))
    keep.observe(element)
    return () => keep.disconnect()
  }, [shown])
  if (!shown) return null

  // The chip toolbar is one tab stop that remembers the chip last focused.
  const enabled = chips.filter(chip => !chip.disabled).map(chip => chip.value)
  const tabStop = enabled.includes(rove) ? rove : enabled[0]
  // A second click on the checked kind clears it, like a second click on a tag chip. (A radio fires no change then.)
  const kindAgain = (event: MouseEvent<HTMLElement>) => {
    const input = event.target as HTMLInputElement
    if (kind && input.name === 'pages-kind' && input.value === kind) onFilter({ kind: '' })
  }

  return <div ref={row} className="pages-filter-row">
    <div className="pages-filters-wide" onClick={kindAgain}>
      {kinds.length > 0 && <Segmented label="filter by kind" name="pages-kind" value={kind as string} onChange={value => onFilter({ kind: value })}
        options={kinds.map(choice => ({ value: choice.value, disabled: choice.disabled,
          label: <>{choice.value ? <><Glyph name={choice.value} />{choice.value}</> : 'all kinds'}<Count choice={choice} /></> }))} />}
      {(chips.length > 0 || more.length > 0) && <div className="pages-chips" role="toolbar" aria-label="filter by tag" onKeyDown={moveInRow}>
        {chips.map(chip => <button key={chip.value} type="button" className="pages-chip" aria-pressed={chip.active} disabled={chip.disabled}
          tabIndex={chip.value === tabStop ? 0 : -1} onFocus={() => setRove(chip.value)} onClick={() => onFilter({ tag: chip.next })}>
          {chip.value}<Count choice={chip} /></button>)}
        {/* One fixed width: an active tag from the menu or a link shows here, in place, instead of adding a chip. */}
        {more.length > 0 && <Menu label="more tags" trigger={<button type="button" className="pages-chip pages-more" data-active={hidden ? '' : undefined}
          aria-label={hidden ? `more tags: ${hidden.value} selected` : `${more.length} more tags`} title={hidden ? `more tags: ${hidden.value}` : undefined}>
          <span className="pages-more-label">{hidden ? hidden.value : `${more.length} more tags`}</span>{hidden && <Count choice={hidden} />}{chevron}</button>}>
          {more.map(entry => <button key={entry.value} type="button" aria-current={entry.active || undefined} disabled={entry.disabled} onClick={() => onFilter({ tag: entry.next })}>
            {entry.value}<Count choice={entry} /></button>)}
        </Menu>}
      </div>}
    </div>
    <div className="pages-filters-narrow">
      {kinds.length > 0 && <span className="pages-filter-select" data-active={kind ? '' : undefined}>
        <Select label="kind" value={kind} onValueChange={value => onFilter({ kind: value })} options={kinds.map(choice => ({
          value: choice.value, label: choice.value || 'all kinds', hint: String(choice.count), disabled: choice.disabled,
          icon: choice.value ? <Glyph name={choice.value} /> : undefined }))} />
      </span>}
      {tagMenu.length > 0 && <span className="pages-filter-select" data-active={tag ? '' : undefined}>
        <Select label="tags" value={tag} onValueChange={value => onFilter({ tag: value })} options={tagMenu.map(choice => ({
          value: choice.value, label: choice.value || 'all tags', hint: String(choice.count), disabled: choice.disabled }))} />
      </span>}
    </div>
  </div>
}
