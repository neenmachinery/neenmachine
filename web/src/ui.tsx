import { modalSelector } from './Dialog'
import { type ButtonHTMLAttributes, forwardRef, type InputHTMLAttributes, type KeyboardEvent as KeyEvent, type ReactNode, useCallback, useEffect, useId, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react'
import { Link, NavLink, type LinkProps, type NavLinkProps } from 'react-router'
import { ariaKeys, shortcuts } from './shortcuts'

export { Checkbox, closePopups, Combobox, DismissLayer, Menu, MultiSelect, popupsOpen, RadioGroup, Select, Tooltip, type ChoiceOption, useClosable } from './choices'

const classes = (...names: (string | undefined)[]) => names.filter(Boolean).join(' ')

// `busy`: the button is working (loading, refreshing, retrying). It stays focusable and ignores presses, because a
// `disabled` button drops keyboard focus to the page. Use `disabled` only for an action that is not available.
export const Button = forwardRef<HTMLButtonElement, ButtonHTMLAttributes<HTMLButtonElement> & { busy?: boolean }>(function Button({ className, type = 'button', busy, onClick, ...props }, ref) {
  return <button {...props} ref={ref} type={type} className={classes('button', className)} data-ui="button"
    aria-disabled={busy || props['aria-disabled']} onClick={busy ? (event) => event.preventDefault() : onClick} />
})

export const IconButton = forwardRef<HTMLButtonElement, ButtonHTMLAttributes<HTMLButtonElement>>(function IconButton({ className, type = 'button', ...props }, ref) {
  return <button {...props} ref={ref} type={type} className={classes('icon-button', className)} data-ui="icon-button" />
})

export function LinkButton({ className, ...props }: Omit<NavLinkProps, 'className'> & { className?: string }) {
  return <NavLink {...props} className={classes('link-button', className)} data-ui="link-button" />
}

export function ListRow({ className, ...props }: Omit<NavLinkProps, 'className'> & { className?: string }) {
  return <NavLink {...props} className={classes('list-row', className)} data-ui="list-row" />
}

export function Breadcrumb({ className, ...props }: LinkProps) {
  return <Link {...props} className={classes('breadcrumb', className)} data-ui="breadcrumb" />
}

export const Input = forwardRef<HTMLInputElement, InputHTMLAttributes<HTMLInputElement>>(function Input({ className, ...props }, ref) {
  return <input {...props} ref={ref} className={classes('input', className)} data-ui="input" />
})

const search = shortcuts.everywhere.search

// 16px line icons, drawn with currentColor so they follow the nav text color.
const paths = {
  home: 'M2.5 7.25 8 2.75l5.5 4.5v6.25h-3.75V10h-3.5v3.5H2.5Z',
  activity: 'M1.75 8.25h2.75l2-5 3 9.5 2-4.5h2.75',
  artifacts: 'M1.75 4.25v8.5h12.5v-7H8l-1.5-1.5Z',
  board: 'M2.25 2.75h11.5v8.5H2.25ZM5.5 11.25l-1 2.5M10.5 11.25l1 2.5M4.75 8.5l2-2.5 2 1.5 2.5-3',
  pages: 'M8 14.25a6.25 6.25 0 1 0 0-12.5 6.25 6.25 0 0 0 0 12.5ZM1.75 8h12.5M8 1.75c-2.25 2.5-2.25 10 0 12.5M8 1.75c2.25 2.5 2.25 10 0 12.5',
  relay: 'M2.5 5.5h10.5M10.5 3l2.5 2.5-2.5 2.5M13.5 10.5H3M5.5 8 3 10.5 5.5 13',
  agent: 'M2.25 3.25h11.5v7.5H7.5L4.5 13.25v-2.5H2.25ZM5.5 7h.01M8 7h.01M10.5 7h.01',
  tasks: 'M2.5 4.25l1.25 1.25 2.25-2.5M2.5 10.75 3.75 12 6 9.5M8.5 4.25h5M8.5 10.75h5',
  page: 'M3.5 1.75h6l3 3v9.5h-9Z',
  menu: 'M2.5 4.5h11M2.5 8h11M2.5 11.5h11',
  close: 'M4 4l8 8M12 4l-8 8',
  sidebar: 'M2.25 2.75h11.5v10.5H2.25ZM6.25 2.75v10.5',
  search: 'M7 12a5 5 0 1 0 0-10 5 5 0 0 0 0 10ZM10.75 10.75l3 3',
  edit: 'M10.5 2.75l2.75 2.75-7.75 7.75H2.75V10.5Z',
}
export type IconName = keyof typeof paths

export function Icon({ name }: { name: IconName }) {
  return (
    <svg className="icon" viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">
      <path d={paths[name]} fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  )
}

// The page's slim top bar: the title on the left, the page's actions on the right.
export function PageHeader({ title, focusable, children }: { title: ReactNode; focusable?: boolean; children?: ReactNode }) {
  return (
    <header className="page-header">
      <h1 tabIndex={focusable ? -1 : undefined}>{title}</h1>
      {children && <div className="page-actions">{children}</div>}
    </header>
  )
}

// A small set of native radios drawn as one joined control: one tab stop, arrow keys switch.
export function Segmented<T extends string>({ label, name, value, options, onChange }: {
  label: string; name: string; value: T; options: { value: T; label: ReactNode; title?: string }[]; onChange: (value: T) => void
}) {
  return <fieldset className="segmented">
    <legend className="sr-only">{label}</legend>
    {options.map((option) => <label key={option.value} title={option.title}>
      <input type="radio" name={name} value={option.value} checked={value === option.value} onChange={() => onChange(option.value)} />{option.label}
    </label>)}
  </fieldset>
}

// Text cut at its start when too long, so its end (file name, nearest folder, agent) stays in view. The rtl box
// moves the cut to the start; the ltr isolate keeps edge characters (`_`, `-`, `/`) in their real place. The inner
// span carries the mask of a flush cut (style.css).
export function CutStart({ className, title, children }: { className: string; title?: string; children: string }) {
  return <span className={className} dir="rtl" title={title}><bdi dir="ltr"><span>{children}</span></bdi></span>
}

// Desktop is wider than the phone layout (ListDetail's `phone` query).
const desktopQuery = () => window.matchMedia('(min-width: 701px)')
const onDesktopChange = (change: () => void) => {
  const query = desktopQuery()
  query.addEventListener('change', change)
  return () => query.removeEventListener('change', change)
}
export const useDesktop = () => useSyncExternalStore(onDesktopChange, () => desktopQuery().matches)

// Search results and narrow or touch layouts use a list, not Finder columns.
export function useFinderColumns(search: string) {
  const [wide, setWide] = useState(() => window.matchMedia('(min-width: 1101px) and (pointer: fine)').matches)
  useEffect(() => {
    const query = window.matchMedia('(min-width: 1101px) and (pointer: fine)')
    const change = () => setWide(query.matches)
    query.addEventListener('change', change)
    return () => query.removeEventListener('change', change)
  }, [])
  return wide && !search
}

// Keys typed into a text field are text, and keys in an open menu (move picker, curl help) belong to it: not shortcuts.
export const typing = (event: KeyboardEvent) => (event.target as HTMLElement).closest('input, textarea, select, [contenteditable=true], .menu') !== null

// Shared dialogs own Escape; page layers and global shortcuts yield while one is open.
export const underModal = () => document.querySelector(modalSelector) !== null

// A key another layer handled, with unexpected modifiers, or under a modal is not a window hotkey.
export const handledKey = (event: KeyboardEvent, metaKey = false) =>
  event.defaultPrevented || Boolean(event.metaKey) !== metaKey || event.ctrlKey || event.altKey || underModal()

// Window hotkeys match the expected Meta state and yield to text fields, menus, modals, and handled events.
export const ignoreHotkey = (event: KeyboardEvent, metaKey = false) => handledKey(event, metaKey) || typing(event)

// A key that ends an IME composition (CJK input) belongs to the composition, not to the list. 229: Safari.
export const composing = (event: KeyEvent) => event.nativeEvent.isComposing || event.keyCode === 229

// Small 16px line icons for the artifacts pages: file kinds, folders and the header actions.
const glyphs: Record<string, string> = {
  folder: 'M1.75 4.25v8.5h12.5v-7H8l-1.5-1.5Z',
  help: 'M8 14.25a6.25 6.25 0 1 0 0-12.5 6.25 6.25 0 0 0 0 12.5ZM6.25 6.4a1.75 1.75 0 1 1 2.45 1.6c-.45.2-.7.55-.7 1.05v.45M8 11.25h.01',
  'folder-plus': 'M1.75 4.25v8.5h12.5v-7H8l-1.5-1.5ZM8 7.5v3.5M6.25 9.25h3.5',
  file: 'M4 1.75h5l3 3v9.5H4ZM9 1.75v3h3',
  text: 'M4 1.75h5l3 3v9.5H4ZM9 1.75v3h3M6 8.5h4M6 11h4',
  image: 'M2.25 2.75h11.5v10.5H2.25ZM2.25 11l3.5-3.5 3 3 2-2 3 3M10.5 5.75h.01',
  audio: 'M3 6.5v3M5.5 4.5v7M8 2.5v11M10.5 5v6M13 7v2',
  video: 'M1.75 3.75h9v8.5h-9ZM10.75 7l3.5-2v6l-3.5-2',
  // Page kinds (video above): an open book, text lines, a pointer and a bar chart.
  lesson: 'M8 4.25C6.5 3.25 4.5 2.75 2.25 2.75v9.5c2.25 0 4.25.5 5.75 1.5 1.5-1 3.5-1.5 5.75-1.5v-9.5c-2.25 0-4.25.5-5.75 1.5ZM8 4.25v9.5',
  explainer: 'M2.5 3.5h11M2.5 6.5h11M2.5 9.5h11M2.5 12.5h6.5',
  interactive: 'M3.5 2.5 12.5 6.5 8.75 7.75 7.5 11.5ZM8.75 7.75l3.75 3.75',
  report: 'M2.5 13.5h11M4.5 11V8M8 11V4M11.5 11V6.5',
  table: 'M2.25 2.75h11.5v10.5H2.25ZM2.25 6.25h11.5M2.25 9.75h11.5M6.5 6.25v7',
  code: 'M5.5 4.5 2 8l3.5 3.5M10.5 4.5 14 8l-3.5 3.5',
  search: 'M7 11.25a4.25 4.25 0 1 0 0-8.5 4.25 4.25 0 0 0 0 8.5ZM10.25 10.25l3 3',
  chevron: 'M6 3.5 10.5 8 6 12.5',
  up: 'M8 13V3M4 7l4-4 4 4',
  upload: 'M8 10.5V2.5M4.5 6 8 2.5 11.5 6M2.5 10.5v3h11v-3',
  terminal: 'M2.25 2.75h11.5v10.5H2.25ZM4.75 6l2 2-2 2M8.5 10.5h3',
  more: 'M3.5 8h.01M8 8h.01M12.5 8h.01',
  move: 'M1.75 4.25v8.5h12.5v-7H8l-1.5-1.5ZM6 9.25h4M8.5 7.5l1.75 1.75L8.5 11',
  trash: 'M2.5 4.25h11M6 4.25v-1.5h4v1.5M3.75 4.25l.75 9h7l.75-9M6.75 6.75v4M9.25 6.75v4',
}
const kindGlyph: Record<string, string> = { image: 'image', audio: 'audio', video: 'video', pdf: 'text', text: 'text', markdown: 'text', html: 'code', json: 'code', csv: 'table' }

export function Glyph({ name }: { name: string }) {
  const d = glyphs[name] ?? glyphs[kindGlyph[name] ?? 'file']
  return (
    <svg className={`glyph file-glyph ${name === 'folder' ? 'folder' : ''}`} viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">
      <path d={d} fill="none" stroke="currentColor" strokeWidth={name === 'more' ? 2.25 : 1.5} strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  )
}

// A press outside an open menu closes it and does nothing else, as in Linear: the click that ends the press
// is swallowed, so it does not also open a row or press a button. A scroll, a key or the next press disarms it.
// A modal dialog (the palette) that opens over the menu closes it too, and presses in that modal are its own.
export function closeOnOutsidePress(inside: () => Node | null | undefined, close: () => void) {
  const inOtherModal = (target: EventTarget | null) => {
    const modal = (target as Element | null)?.closest?.(modalSelector)
    return !!modal && !modal.contains(inside() ?? null)
  }
  const onFocusIn = (event: FocusEvent) => inOtherModal(event.target) && close()
  const onPointerDown = (event: PointerEvent) => {
    if (inside()?.contains(event.target as Node) || inOtherModal(event.target)) return
    close()
    const swallow = (event: Event) => {
      if (event.type === 'click') {
        event.preventDefault()
        event.stopPropagation()
      }
      for (const type of disarm) window.removeEventListener(type, swallow, true)
    }
    // Added during this pointerdown's dispatch, so this pointerdown does not reach it.
    const disarm = ['click', 'pointerdown', 'pointercancel', 'keydown']
    for (const type of disarm) window.addEventListener(type, swallow, true)
  }
  window.addEventListener('pointerdown', onPointerDown, true)
  window.addEventListener('focusin', onFocusIn, true)
  return () => {
    window.removeEventListener('pointerdown', onPointerDown, true)
    window.removeEventListener('focusin', onFocusIn, true)
  }
}

// The page's search box, with a search glyph and a `/` hint. `/` focuses it from outside text fields, escape
// clears it and gives the keys back to the list, and down moves into the results (the list's one tab stop).
// `onEscape` takes an Escape first (true when it did), and the field keeps its query and focus.
export function SearchField({ value, onChange, label, placeholder, onEscape }: { value: string; onChange: (value: string) => void; label: string; placeholder: string; onEscape?: () => boolean }) {
  const input = useRef<HTMLInputElement>(null)
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (!shortcuts.everywhere.search.keys.includes(event.key) || ignoreHotkey(event)) return
      event.preventDefault()
      input.current?.focus()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [])
  return (
    <div className="search-field">
      <Glyph name="search" />
      <input ref={input} className="input" type="search" aria-label={label} placeholder={placeholder} title={`${label} (${search.keys[0]})`} aria-keyshortcuts={ariaKeys(search)}
        autoComplete="off" spellCheck={false} value={value} onChange={(event) => onChange(event.target.value)} onKeyDown={(event) => {
          const row = event.key === 'ArrowDown' && document.querySelector<HTMLElement>('.list-column a[tabindex="0"]')
          if (row) row.focus()
          else if (event.key === 'Escape' && onEscape?.()) { /* handled by the page */ }
          else if (event.key === 'Escape') {
            onChange('')
            event.currentTarget.blur()
          } else return
          event.preventDefault()
        }} />
      {/* The field's one clear control (the native one is hidden): a press keeps focus in the input. */}
      {value && <IconButton className="search-clear" aria-label="clear search" onPointerDown={(event) => event.preventDefault()}
        onClick={() => { onChange(''); input.current?.focus() }}><Icon name="close" /></IconButton>}
      <kbd aria-hidden="true">{search.keys[0]}</kbd>
    </div>
  )
}

// Keep the CSS-aligned popover next to its trigger without letting an edge cut off its contents.
function useMenuBounds(open: boolean, button: { current: HTMLButtonElement | null }, pop: { current: HTMLDivElement | null }) {
  useLayoutEffect(() => {
    const trigger = button.current, menu = pop.current
    if (!open || !trigger || !menu) return
    const position = () => {
      for (const prop of ['--menu-x', '--menu-y', '--menu-room']) menu.style.removeProperty(prop)
      if (getComputedStyle(menu).position === 'fixed') return
      const edge = 8, gap = 4
      const viewport = document.documentElement
      const target = trigger.getBoundingClientRect(), box = menu.getBoundingClientRect()
      const below = viewport.clientHeight - edge - target.bottom - gap
      const above = target.top - gap - edge
      const preferAbove = box.bottom <= target.top
      const preferred = preferAbove ? above : below
      const flip = box.height > preferred && (preferAbove ? below : above) > preferred
      const up = preferAbove !== flip
      menu.style.setProperty('--menu-room', `${Math.max(0, up ? above : below)}px`)
      const height = menu.getBoundingClientRect().height
      const y = up ? target.top - gap - height : target.bottom + gap
      const rest = menu.getBoundingClientRect()
      const x = Math.max(edge, Math.min(box.left, viewport.clientWidth - edge - rest.width))
      menu.style.setProperty('--menu-x', `${x - rest.left}px`)
      menu.style.setProperty('--menu-y', `${y - rest.top}px`)
    }
    position()
    const observer = new ResizeObserver(position)
    observer.observe(menu)
    observer.observe(trigger)
    const onScroll = (event: Event) => {
      if (!(event.target instanceof Node) || !menu.contains(event.target)) position()
    }
    window.addEventListener('resize', position)
    window.addEventListener('scroll', onScroll, true)
    return () => {
      observer.disconnect()
      window.removeEventListener('resize', position)
      window.removeEventListener('scroll', onScroll, true)
    }
  }, [open, button, pop])
}

// Focus moves in on open and returns on trigger toggle, Escape, or content close (unless it opts out).
// Outside dismissal leaves focus alone.
export function LegacyMenu({ label, icon, text, children }: { label: string; icon?: string; text?: ReactNode; children: (close: (refocus?: boolean) => void) => ReactNode }) {
  const [session, setSession] = useState<symbol | null>(null)
  const requested = useRef(session)
  const open = session !== null
  const anchor = useRef<HTMLSpanElement>(null)
  const button = useRef<HTMLButtonElement>(null)
  const pop = useRef<HTMLDivElement>(null)
  const id = useId()
  useMenuBounds(open, button, pop)

  const transition = useCallback((action: 'toggle' | 'close', restore: boolean, from = requested.current) => {
    const trigger = button.current
    if (!trigger?.isConnected || from !== requested.current) return
    // Read pending transitions before React commits; an async close only owns its original opening.
    const next = action === 'toggle' && !from ? Symbol() : null
    if (next === from) return
    requested.current = next
    setSession(next)
    if (!next && restore) trigger.focus()
  }, [])

  useEffect(() => {
    const dialog = pop.current
    if (!session || session !== requested.current || !dialog) return
    const candidates = dialog.querySelectorAll<HTMLElement>('input, button, select, textarea, a[href], [tabindex]')
    const focused = Array.from(candidates).some(target => {
      if (target.tabIndex < 0 || target.matches(':disabled, input[type="hidden"]') || target.closest('[hidden], [inert]') ||
          !target.getClientRects().length || getComputedStyle(target).visibility !== 'visible') return false
      target.focus()
      return document.activeElement === target
    })
    if (!focused) dialog.focus()
    const onKeyDown = (event: KeyboardEvent) => {
      // A modal over the menu owns Escape; a menu inside the modal (a filter sheet) closes first.
      const modal = document.querySelector(modalSelector)
      if (event.key !== 'Escape' || event.defaultPrevented || session !== requested.current || (modal && !modal.contains(anchor.current))) return
      event.preventDefault()
      if (modal) event.stopPropagation()
      transition('close', true, session)
    }
    // Capture: escape closes the menu before the panel around it sees the key and closes too.
    window.addEventListener('keydown', onKeyDown, true)
    const release = closeOnOutsidePress(() => anchor.current, () => transition('close', false, session))
    return () => {
      window.removeEventListener('keydown', onKeyDown, true)
      release()
    }
  }, [session, transition])

  return (
    <span ref={anchor} className="menu-anchor">
      <button ref={button} type="button" className={text ? 'button' : 'icon-button'} aria-label={text ? undefined : label}
        title={label} aria-expanded={open} aria-controls={open ? id : undefined} onClick={() => transition('toggle', true)}>
        {icon && <Glyph name={icon} />}{text && <span className="label">{text}</span>}
      </button>
      {open && <div ref={pop} id={id} className="menu" role="dialog" aria-label={label} tabIndex={-1}>
        {children((refocus = true) => transition('close', refocus, session))}
      </div>}
    </span>
  )
}

// One choice in a filter menu (and later the command palette): `group` heads a section, `hint` sits muted on the right.
export type Option = { value: string; label: string; group?: string; icon?: ReactNode; hint?: ReactNode }

// The active option after a list key, or null when the key is not a list key. Ends do not wrap.
export function listStep(key: string, active: number, count: number): number | null {
  if (key === 'ArrowDown') return Math.min(active + 1, count - 1)
  if (key === 'ArrowUp') return Math.max(active - 1, 0)
  if (key === 'Home') return 0
  if (key === 'End') return count - 1
  return null
}

// Home and End in a filter box with text move its caret, not the list.
export const caretKey = (event: KeyEvent) =>
  (event.key === 'Home' || event.key === 'End') && event.target instanceof HTMLInputElement && event.target.value !== ''

// Type-ahead: the next option after `active` (wrapping) whose label starts with the typed character, or null.
export function typeahead(options: Option[], active: number, key: string): number | null {
  if (key.length !== 1 || key === ' ') return null
  const letter = key.toLowerCase()
  for (let step = 1; step <= options.length; step++) {
    const index = (active + step) % options.length
    if (options[index].label.toLowerCase().startsWith(letter)) return index
  }
  return null
}

// A listbox of options, with section labels where the group changes. Focus stays on the element that owns
// `aria-activedescendant` (the listbox itself or a filter input); `${id}-${index}` names each option.
function OptionList({ id, options, active, selected, onActive, onPick, ...focus }: {
  id: string; options: Option[]; active: number; selected?: string; onActive: (index: number) => void; onPick: (option: Option) => void
  tabIndex?: number; 'aria-activedescendant'?: string; 'aria-label'?: string; onKeyDown?: (event: KeyEvent) => void
}) {
  const list = useRef<HTMLDivElement>(null)
  const icons = options.some((option) => option.icon)
  // A block body: Chrome's scrollIntoView returns a promise, which React would call as a cleanup.
  useEffect(() => {
    list.current?.querySelector(`[id="${id}-${active}"]`)?.scrollIntoView({ block: 'nearest' })
  }, [id, active])
  return (
    <div ref={list} id={id} role="listbox" className="option-list" {...focus}>
      {options.map((option, index) => <div key={option.value} role="presentation">
        {option.group && option.group !== options[index - 1]?.group && <div aria-hidden="true" className="option-group">{option.group}</div>}
        <div id={`${id}-${index}`} role="option" aria-selected={option.value === selected}
          className={`menu-row ${index === active ? 'option active' : 'option'}`}
          onPointerMove={() => index !== active && onActive(index)} onPointerDown={(event) => event.preventDefault()} onClick={() => onPick(option)}>
          {icons && <span className="option-icon">{option.icon}</span>}
          <span className="option-copy">
            <span className="option-label">{option.group && <span className="sr-only">{option.group} </span>}{option.label}</span>
            {option.hint && <span className="option-hint">{option.hint}</span>}
          </span>
          <svg className="option-check" viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M3.5 8.5 6.5 11.5 12.5 4.5" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" /></svg>
        </div>
      </div>)}
    </div>
  )
}

// A Linear-style filter chip: "label value", a popover listbox to pick another value. Lists past 10 options get
// a type-to-filter box; the list itself takes type-ahead and Space. `active` marks a value that is not the default.
export function FilterMenu({ label, value, options, onChange, active }: { label: string; value: string; options: Option[]; onChange: (value: string) => void; active?: boolean }) {
  const [open, setOpen] = useState(false)
  const [text, setText] = useState('')
  const [index, setIndex] = useState(0)
  const anchor = useRef<HTMLSpanElement>(null)
  const button = useRef<HTMLButtonElement>(null)
  const pop = useRef<HTMLDivElement>(null)
  const id = useId()
  useMenuBounds(open, button, pop)
  const current = options.find((option) => option.value === value)
  const filterable = options.length > 10
  const needle = text.trim().toLowerCase()
  const shown = needle ? options.filter((option) => `${option.group ?? ''} ${option.label}`.toLowerCase().includes(needle)) : options

  // Focus always moves in, so a hardware Escape reaches the menu. A tap focuses the list, not the filter box,
  // so the on-screen keyboard stays down.
  const focusText = useRef(true)
  const show = (byKey: boolean) => {
    focusText.current = byKey || matchMedia('(pointer: fine)').matches
    setText('')
    setIndex(Math.max(0, options.findIndex((option) => option.value === value)))
    setOpen(true)
  }
  const close = (refocus: boolean) => {
    setOpen(false)
    if (refocus) button.current?.focus()
  }
  const pick = (option: Option) => {
    close(true)
    if (option.value !== value) onChange(option.value)
  }

  useEffect(() => {
    if (!open) return
    anchor.current?.querySelector<HTMLElement>(focusText.current ? '.menu input, .menu [role=listbox]' : '.menu [role=listbox]')?.focus({ preventScroll: true })
    return closeOnOutsidePress(() => anchor.current, () => setOpen(false))
  }, [open])

  // Escape closes this layer only; Tab closes and lets focus move on from the button.
  const onKeyDown = (event: KeyEvent) => {
    if (composing(event) || caretKey(event)) return
    // Keys in the list itself, not in the filter box: a letter jumps, Space picks.
    const inList = event.currentTarget.getAttribute('role') === 'listbox'
    const plain = inList && !event.ctrlKey && !event.metaKey && !event.altKey
    const next = listStep(event.key, index, shown.length) ?? (plain ? typeahead(shown, index, event.key) : null)
    if (next !== null) setIndex(Math.max(next, 0))
    else if ((event.key === 'Enter' || (plain && event.key === ' ')) && shown[index]) pick(shown[index])
    else if (event.key === 'Escape') close(true)
    else if (event.key === 'Tab') return close(true)
    else return
    event.preventDefault()
    event.stopPropagation()
  }
  const descendant = shown.length ? `${id}-${index}` : undefined

  return (
    <span ref={anchor} className="menu-anchor filter-menu">
      <button ref={button} type="button" className={active ? 'button filter active' : 'button filter'} aria-haspopup="listbox" aria-expanded={open}
        aria-controls={open ? id : undefined} onClick={(event) => (open ? close(false) : show(event.detail === 0))}
        onKeyDown={(event) => {
          if (event.key !== 'ArrowDown' || open) return
          event.preventDefault()
          show(true)
        }}>
        <span className={active ? 'filter-name' : 'sr-only'}>{label}</span>
        <span className="filter-value">{current?.group && <>{current.group} </>}{current?.label ?? value}</span>
        <svg className="glyph" viewBox="0 0 16 16" width="12" height="12" aria-hidden="true"><path d="M4.5 6.5 8 10l3.5-3.5" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" /></svg>
      </button>
      {open && <div ref={pop} className="menu filter-pop">
        {filterable && <input className="option-filter" type="text" role="combobox" aria-label={`filter ${label}`} placeholder={`filter ${label}…`}
          aria-expanded="true" aria-controls={id} aria-autocomplete="list" aria-activedescendant={descendant} autoComplete="off" spellCheck={false}
          value={text} onChange={(event) => { setText(event.target.value); setIndex(0) }} onKeyDown={onKeyDown} />}
        <OptionList id={id} options={shown} active={index} selected={value} onActive={setIndex} onPick={pick} aria-label={label}
          tabIndex={-1} aria-activedescendant={descendant} onKeyDown={onKeyDown} />
        {shown.length === 0 && <p className="option-empty">no match</p>}
      </div>}
    </span>
  )
}

// A page that is one state instead of its content (loading, not found, unavailable): the page's title bar, one
// message and its way out, framed the same on every page. Failures are alerts; loading is a status.
export function PageState({ title, header = title, page = '', role, message, action }: {
  title: string; header?: ReactNode; page?: string; role?: 'alert'; message: ReactNode; action?: ReactNode
}) {
  return (
    <main className={`page ${page}`}>
      <title>{`${title} · neenmachine`}</title>
      <PageHeader title={header} />
      <StateMessage role={role} message={message} action={action} />
    </main>
  )
}

// The state's message and its way out, also under a page's own header and tabs (relay).
export function StateMessage({ role, message, action }: { role?: 'alert'; message: ReactNode; action?: ReactNode }) {
  return (
    <div className="page-body page-state">
      <p role={role}>{message}</p>
      {action}
    </div>
  )
}
