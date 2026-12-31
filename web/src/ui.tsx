import { modalSelector } from './Dialog'
import { type ButtonHTMLAttributes, type ComponentProps, forwardRef, type InputHTMLAttributes, type KeyboardEvent as KeyEvent, type ReactNode, type TextareaHTMLAttributes, useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { Link, NavLink, type LinkProps, type NavLinkProps } from 'react-router'
import { ariaKeys, shortcuts } from './shortcuts'
import { popupsOpen } from './choices'

export { CheckGroup, CheckMenu, Checkbox, closePopups, Combobox, DismissLayer, Menu, MultiSelect, Popover, popupsOpen, RadioGroup, Select, Tooltip, type ChoiceOption, useClosable } from './choices'

const classes = (...names: (string | undefined)[]) => names.filter(Boolean).join(' ')

export const focusStyle = 'outline-none focus-visible:focus-indicator'
const target = 'min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse'
const flat = 'box-border rounded-control touch-manipulation scroll-m-(--focus-space)'
const transparent = classes(flat, 'bg-transparent')
const press = '[@media(hover:hover)_and_(pointer:fine)]:enabled:not-aria-disabled:hover:underline enabled:not-aria-disabled:active:underline data-[popup-open]:underline aria-expanded:underline'
const disabled = 'disabled:cursor-default aria-disabled:cursor-default forced-colors:disabled:text-[GrayText] forced-colors:aria-disabled:text-[GrayText] forced-colors:disabled:opacity-100 forced-colors:aria-disabled:opacity-100'

// Base Dialog.Close uses these same native control treatments without changing its Base UI render path.
export const buttonStyle = classes(transparent, focusStyle, press, disabled,
  'inline-flex items-center justify-center gap-[6px] px-[10px] py-0 font-mono text-xs font-medium text-fg no-underline select-none cursor-pointer',
  'disabled:opacity-55 aria-disabled:opacity-55 aria-pressed:underline aria-selected:underline [&.ghost]:text-muted [&.ghost]:aria-pressed:text-fg [&.ghost]:aria-selected:text-fg [&.danger]:text-danger data-[failed]:text-danger [&.primary:not(.agent-compose_>_*)]:bg-fg [&.primary:not(.agent-compose_>_*)]:text-canvas [&.primary_.glyph]:text-current [.agent-compose_>&]:text-muted [.agent-compose_>&]:bg-transparent [.agent-compose_>&]:disabled:opacity-55 [.agent-account-remove&]:enabled:not-aria-disabled:text-danger [&.filter-clear]:px-[6px] [&.filter-clear]:font-normal [&_.glyph]:-ml-[2px]',
  '[.poll-status_>&]:px-0 [.poll-status_>&]:h-auto [.poll-status_>&]:[font:inherit] [.poll-status_>&:not([data-failed])]:text-inherit [.agent-compose_>&]:px-0')
export const iconButtonStyle = classes(transparent, focusStyle, press, disabled, target,
  'inline-grid size-target-pointer pointer-coarse:size-target-coarse place-items-center p-0 text-muted cursor-pointer disabled:opacity-35 aria-disabled:opacity-35 data-[failed]:text-danger')
const fieldStyle = classes(transparent, 'border-0', focusStyle, target,
  'px-[10px] font-mono text-base [@media(max-width:700px)]:text-input-touch pointer-coarse:text-input-touch text-fg placeholder:text-muted')
const inputStyle = classes(fieldStyle, 'h-target-pointer pointer-coarse:h-target-coarse py-0')

// `busy`: the button is working (loading, refreshing, retrying). It stays focusable, sets `aria-disabled` and
// `aria-busy`, and ignores presses, because a `disabled` button drops keyboard focus to the page. Use `disabled` only
// for an action that is not available.
// `failed`: the button's last write failed (`data-failed`). Give it with `busy` on a guarded write button (onePress.ts):
// when busy ends failed, the next press is a retry and acts at once.
export const Button = forwardRef<HTMLButtonElement, ButtonHTMLAttributes<HTMLButtonElement> & { busy?: boolean; failed?: boolean }>(function Button({ className, type = 'button', busy, failed, onClick, ...props }, ref) {
  return <button {...props} ref={ref} type={type} className={classes('button', buttonStyle, target, 'h-target-pointer pointer-coarse:h-target-coarse', className)} data-primitive="" data-ui="button" data-failed={failed || undefined}
    aria-disabled={busy || props['aria-disabled']} aria-busy={busy || props['aria-busy']} onClick={busy ? (event) => event.preventDefault() : onClick} />
})

export const IconButton = forwardRef<HTMLButtonElement, ButtonHTMLAttributes<HTMLButtonElement> & { failed?: boolean }>(function IconButton({ className, type = 'button', failed, ...props }, ref) {
  return <button {...props} ref={ref} type={type} className={classes('icon-button', iconButtonStyle, className)} data-primitive="" data-ui="icon-button" data-failed={failed || undefined} />
})

export function LinkButton({ className, ...props }: Omit<NavLinkProps, 'className'> & { className?: string }) {
  return <NavLink {...props} className={classes('link-button', transparent, focusStyle, target, 'px-[6px]', className)} data-primitive="" data-ui="link-button" />
}

export function ListRow({ className, ...props }: Omit<NavLinkProps, 'className'> & { className?: string }) {
  return <NavLink {...props} className={classes('list-row', flat, 'border-0', focusStyle, target, 'px-2 aria-[current=page]:text-fg aria-[current=page]:underline', className)} data-primitive="" data-ui="list-row" />
}

export function Breadcrumb({ className, ...props }: LinkProps) {
  return <Link {...props} className={classes('breadcrumb', transparent, focusStyle, target, 'px-[6px] active:underline', className)} data-primitive="" data-ui="breadcrumb" />
}

export const Input = forwardRef<HTMLInputElement, InputHTMLAttributes<HTMLInputElement>>(function Input({ className, ...props }, ref) {
  return <input {...props} ref={ref} className={classes('input', inputStyle, className)} data-primitive="" data-ui="input" />
})

// A single-line name in storage, with visual wrapping. Enter submits; it never inserts a newline.
export const NameField = forwardRef<HTMLTextAreaElement, TextareaHTMLAttributes<HTMLTextAreaElement>>(function NameField({ className, onKeyDown, onInput, ...props }, ref) {
  return <textarea {...props} ref={ref} rows={1} enterKeyHint="done" data-primitive="" data-ui="input"
    className={classes('input', fieldStyle, 'h-auto min-w-0 max-w-full resize-none wrap-anywhere py-2 [field-sizing:content]', className)}
    onInput={event => {
      const field = event.currentTarget
      if (!event.nativeEvent.isTrusted || !(event.nativeEvent as InputEvent).isComposing) {
        const value = field.value.replace(/[\r\n]/g, '')
        if (value !== field.value) field.value = value
      }
      onInput?.(event)
    }}
    onKeyDown={event => {
      onKeyDown?.(event)
      if (event.defaultPrevented || composing(event) || event.key !== 'Enter') return
      event.preventDefault()
      if (!event.currentTarget.readOnly) event.currentTarget.form?.requestSubmit()
    }} />
})

const search = shortcuts.everywhere.search

// 16px line icons, drawn with currentColor so they follow the nav text color.
const paths = {
  board: 'M2.25 2.75h11.5v8.5H2.25ZM5.5 11.25l-1 2.5M10.5 11.25l1 2.5M4.75 8.5l2-2.5 2 1.5 2.5-3',
  agent: 'M2.25 3.25h11.5v7.5H7.5L4.5 13.25v-2.5H2.25ZM5.5 7h.01M8 7h.01M10.5 7h.01',
  tasks: 'M2.5 4.25l1.25 1.25 2.25-2.5M2.5 10.75 3.75 12 6 9.5M8.5 4.25h5M8.5 10.75h5',
  page: 'M3.5 1.75h6l3 3v9.5h-9Z',
  close: 'M4 4l8 8M12 4l-8 8',
  search: 'M7 12a5 5 0 1 0 0-10 5 5 0 0 0 0 10ZM10.75 10.75l3 3',
  edit: 'M10.5 2.75l2.75 2.75-7.75 7.75H2.75V10.5Z',
}
type IconName = keyof typeof paths

export function Icon({ name }: { name: IconName }) {
  return (
    <svg className="icon shrink-0" viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">
      <path d={paths[name]} fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  )
}

const headingRegion = 'box-border flex shrink-0 items-center gap-4 px-gutter py-[10px] [@media(max-width:700px)]:py-2'
const pageActions = 'page-actions flex min-w-0 items-center gap-2'

// Place inside the route's main; the route supplies its primary control and owns its behavior.
// The title's top inset centers its first line on the action target, even when the text wraps.
// When the header is narrow (a phone, or a tablet column beside the sidebar) the description runs full width under the
// title and actions, not in the narrow column the actions leave beside the title: the header's own width decides.
export function PageHeader({ title, description, action }: { title: string; description?: ReactNode; action?: ReactNode }) {
  return <header className="@container/header min-w-0 shrink-0 font-mono [--title-inset:5px] pointer-coarse:min-[701px]:[--title-inset:7px] max-[700px]:[--title-inset:10px]">
    <div className={classes('grid min-w-0 items-start gap-x-5', action ? 'grid-cols-[minmax(0,1fr)_auto] @max-[50rem]/header:gap-x-3' : 'grid-cols-1')}>
      <div className={classes('min-w-0', action ? 'pt-(--title-inset) @max-[50rem]/header:contents' : undefined)}>
        <h1 tabIndex={-1} className={classes('m-0 min-w-0 font-mono text-title font-normal tracking-[-.01em] wrap-anywhere max-[700px]:text-2xl', action ? '@max-[50rem]/header:pt-(--title-inset)' : undefined)}>{title}</h1>
        {description && <p className={classes('m-0 text-sm/[17px] text-muted wrap-anywhere', action ? '@max-[50rem]/header:col-span-2 @max-[50rem]/header:row-start-2' : undefined)}>{description}</p>}
      </div>
      {action && <div className="col-start-2 row-start-1">{action}</div>}
    </div>
  </header>
}

// Existing route layout: keep a heading for screen readers and route landing.
export function RouteActions({ title, children }: { title: string; children?: ReactNode }) {
  return <>
    <h1 className="sr-only" tabIndex={-1}>{title}</h1>
    {children && <header className={`route-actions ${headingRegion} justify-end`}><div className={pageActions}>{children}</div></header>}
  </>
}

// Content titles and breadcrumbs still belong in the page. A neighboring action is not part of the heading name.
export function ContentHeader({ title, beside, children }: { title: ReactNode; beside?: ReactNode; children?: ReactNode }) {
  const heading = <h1 className="m-0 min-w-0 wrap-anywhere text-xl">{title}</h1>
  return <header className="content-header box-border flex shrink-0 items-center justify-between gap-4 px-gutter py-1.5">
    {beside ? <div className="page-title">{heading}{beside}</div> : heading}
    {children && <div className={pageActions}>{children}</div>}
  </header>
}

// A small set of native radios drawn as one joined control: one tab stop, arrow keys switch.
export function Segmented<T extends string>({ label, name, value, options, onChange }: {
  label: string; name: string; value: T; options: { value: T; label: ReactNode; title?: string }[]; onChange: (value: T) => void
}) {
  return <fieldset className="segmented m-0 inline-flex min-w-0 flex-none gap-[2px] border-0 p-[2px] pointer-coarse:p-0">
    <legend className="sr-only">{label}</legend>
    {options.map((option) => <label key={option.value} title={option.title} data-primitive="" className={classes(target, 'relative inline-flex items-center gap-[6px] whitespace-nowrap px-2 font-mono text-(length:--text-xs) font-medium text-muted select-none cursor-pointer touch-manipulation pointer-coarse:px-[10px] pointer-coarse:text-(length:--text-base) has-checked:text-fg has-checked:underline has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-fg -outline-offset-2 forced-colors:has-[:focus-visible]:outline-[Highlight] [@media(hover:hover)_and_(pointer:fine)]:hover:underline')}>
      <span aria-hidden="true" className="w-[3ch] shrink-0 whitespace-pre font-code [[data-primitive]:not(:has(:checked))>&]:hidden">(*)</span><span aria-hidden="true" className="w-[3ch] shrink-0 whitespace-pre font-code [[data-primitive]:has(:checked)>&]:hidden">( )</span>
      <input data-primitive="" className="absolute inset-0 size-full m-0 opacity-0 cursor-inherit" type="radio" name={name} value={option.value} checked={value === option.value} onChange={() => onChange(option.value)} />{option.label}
    </label>)}
  </fieldset>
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

// Keys typed into a text field are text, and keys in an open list, menu or popover belong to it: not shortcuts.
export const typing = (event: KeyboardEvent) => (event.target as HTMLElement).closest('input, textarea, select, [contenteditable=true], .choice-popup') !== null

// Shared dialogs own Escape; page layers and global shortcuts yield while one is open.
export const underModal = () => document.querySelector(modalSelector) !== null

// An open list or menu marks its trigger expanded; a tooltip's trigger is marked open, not expanded.
export const expandedTrigger = '[aria-haspopup][aria-expanded="true"]'
// Focus that the app moves to a page's landing shows its ring only when the user's last input was a key: not after a
// press or on load, where both engines would ring an element focused by script (WebKit after a link press as well).
// main.tsx starts watching the input.
let keyed = false
export function watchInputKind() {
  document.addEventListener('keydown', () => { keyed = true }, true)
  document.addEventListener('pointerdown', () => { keyed = false }, true)
}
export const focusLanding = (landing: HTMLElement) => landing.focus({ preventScroll: true, focusVisible: keyed })

// A dialog, list or menu holds focus while it is open; nothing that lands focus takes it from one.
export const holdsFocus = () => underModal() || popupsOpen() || document.querySelector(expandedTrigger) !== null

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
  plus: 'M3.5 8h9M8 3.5v9',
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
  stop: 'M4 4h8v8H4Z',
  upload: 'M8 10.5V2.5M4.5 6 8 2.5 11.5 6M2.5 10.5v3h11v-3',
  terminal: 'M2.25 2.75h11.5v10.5H2.25ZM4.75 6l2 2-2 2M8.5 10.5h3',
  'open-page': 'M7 3H3v10h10V9M8 8l5-5M9 3h4v4',
  account: 'M10.5 5a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0ZM3 13v-1a5 3 0 0 1 10 0v1Z',
  more: 'M3.5 8h.01M8 8h.01M12.5 8h.01',
  done: 'M3 8.5 6.5 12 13 4.5',
  // A page series: a sheet with another behind it.
  series: 'M5.25 2.25h8.5v8.5M2.25 5.25h8.5v8.5h-8.5Z',
  move: 'M1.75 4.25v8.5h12.5v-7H8l-1.5-1.5ZM6 9.25h4M8.5 7.5l1.75 1.75L8.5 11',
  trash: 'M2.5 4.25h11M6 4.25v-1.5h4v1.5M3.75 4.25l.75 9h7l.75-9M6.75 6.75v4M9.25 6.75v4',
}
const kindGlyph: Record<string, string> = { image: 'image', audio: 'audio', video: 'video', pdf: 'text', text: 'text', markdown: 'text', html: 'code', json: 'code', csv: 'table' }

export function Glyph({ name }: { name: string }) {
  const d = glyphs[name] ?? glyphs[kindGlyph[name] ?? 'file']
  return (
    <svg className={`glyph shrink-0 ${name === 'folder' ? 'text-fg' : 'text-muted'}`} viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">
      <path d={d} fill={name === 'stop' ? 'currentColor' : 'none'} stroke="currentColor" strokeWidth={name === 'more' ? 2.25 : 1.5} strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  )
}

// Gives the keys back to the page's list: its tab-stop row, else the Finder's current column; with `row`, only a
// target with a row to land on (↓). Without `row`, a list with no rows takes the keys too (Escape, to close its panel).
export function focusList(row = false) {
  const list = document.querySelector<HTMLElement>(`.list-column [tabindex="0"], .finder-rows[data-current]${row ? ':has([role="option"])' : ''}`)
    ?? (row ? null : document.querySelector<HTMLElement>('.list-column'))
  list?.focus({ preventScroll: true })
  return !!list
}

// The one owner of a search field's keys, for every page. True when it handled the key.
// - ↓ goes to the list's first row target; with no row (zero results) focus stays in the field. A page whose list
//   is not a `focusList` target (pages) keeps its own ↓.
// - Escape: `onEscape` first (the page's own use); else a typed query clears and focus stays in the field; else an
//   empty field gives the keys to the list, so the next Escape closes its panel; with no list it leaves the field.
function searchFieldKey(key: string, field: HTMLInputElement, clear: (() => void) | null, onEscape?: () => boolean) {
  if (key === 'ArrowDown') return focusList(true)
  if (key !== 'Escape') return false
  if (onEscape?.()) return true
  if (clear) clear()
  else if (!focusList()) field.blur()
  return true
}

// The page's search box, with a search glyph and a `/` hint. `/` focuses it from outside text fields; ↓ and Escape
// are `searchFieldKey`'s.
// `onEscape` takes an Escape first (true when it did), and the field keeps its query and focus.
export function SearchField({ id, value, onChange, label, placeholder, onEscape, describedBy }: { id?: string; value: string; onChange: (value: string) => void; label: string; placeholder: string; onEscape?: () => boolean; describedBy?: string }) {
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
    <div className="search-field relative flex w-64 max-w-full items-center [@media(max-width:700px)]:w-auto [&>.glyph]:pointer-events-none [&>.glyph]:absolute [&>.glyph]:left-2 [&>.glyph]:size-3.5 [&>.glyph]:text-muted [&_kbd]:pointer-events-none [&_kbd]:absolute [&_kbd]:right-1.5 [&_kbd]:text-muted focus-within:[&_kbd]:hidden has-[input:not(:placeholder-shown)]:[&_kbd]:hidden pointer-coarse:[&_kbd]:hidden">
      <Glyph name="search" />
      <input id={id} ref={input} className={classes('input', inputStyle, 'w-full pl-7 text-ellipsis [&::-webkit-search-cancel-button]:hidden [.activity_&]:min-w-0 pointer-fine:placeholder-shown:pr-[30px] [.search-field:has(.search-clear)_&]:pr-7')} data-primitive="" type="search" aria-label={label} aria-describedby={describedBy} placeholder={placeholder} title={`${label} (${search.keys[0]})`} aria-keyshortcuts={ariaKeys(search)}
        autoComplete="off" spellCheck={false} value={value} onChange={(event) => onChange(event.target.value)} onKeyDown={(event) => {
          // An overlay keeps list focus inside it; an empty search lets the overlay handle Escape.
          if (event.currentTarget.closest('[role="dialog"]')) {
            if (event.key !== 'Escape' || composing(event)) return
            if (!event.repeat && !onEscape?.()) {
              if (!value) return
              onChange('')
            }
            event.preventDefault()
            event.stopPropagation()
            return
          }
          if (searchFieldKey(event.key, event.currentTarget, value ? () => onChange('') : null, onEscape)) event.preventDefault()
        }} />
      {/* The field's one clear control (the native one is hidden): a press keeps focus in the input. */}
      {value && <IconButton className="search-clear absolute right-0.5 [--spacing-target-pointer:24px] [&_.icon]:size-3 pointer-coarse:right-0 pointer-coarse:justify-items-end pointer-coarse:pr-[9px]" aria-label="clear search" onPointerDown={(event) => event.preventDefault()}
        onClick={() => { onChange(''); input.current?.focus() }}><Icon name="close" /></IconButton>}
      <kbd aria-hidden="true">{search.keys[0]}</kbd>
    </div>
  )
}

// The active option after a list key, or null when the key is not a list key. Ends do not wrap.
export function listStep(key: string, active: number, count: number): number | null {
  if (key === 'ArrowDown') return Math.min(active + 1, count - 1)
  if (key === 'ArrowUp') return Math.max(active - 1, 0)
  if (key === 'Home') return 0
  if (key === 'End') return count - 1
  return null
}

// A page that is one state instead of its content (loading, not found, unavailable): the page's title bar, one
// message and its way out, framed the same on every page. Failures are alerts; loading is a status.
export function PageState({ title, header = title, page = '', role, message, action }: {
  title: string; header?: ReactNode; page?: string; role?: 'alert'; message: ReactNode; action?: ReactNode
}) {
  return (
    <main className={`page ${page} [.content>&]:max-w-none [.content>&]:p-0`}>
      <title>{`${title} · neenmachine`}</title>
      <ContentHeader title={header} />
      <StateMessage role={role} message={message} action={action} />
    </main>
  )
}

// The state's message and its way out, also under a page's own header and tabs (relay).
export function StateMessage({ role, message, action }: { role?: 'alert' | 'status'; message: ReactNode; action?: ReactNode }) {
  return (
    <div className="page-body page-state box-border max-w-reading wrap-anywhere px-gutter pt-7 pb-16 [&>p]:m-0 [&>p]:mb-4">
      <p role={role} className={readingStyle}>{message}</p>
      {action}
    </div>
  )
}

// Shared layout for read-only metadata. Callers own their context-specific adjustments.
export const metaStyle = 'meta flex flex-wrap gap-x-[1.5ch] text-muted'

// A host:port (with its scheme, when it has one) inside a sentence shows in the code font, like every other id.
// The host is localhost, an IPv4 or bracketed IPv6 address, or a dotted name ending in a letter label, so times
// (12:45) and ratios (16:9) stay prose.
const hostPort = /((?:[a-z][a-z0-9+.-]*:\/\/)?(?:localhost|\d{1,3}(?:\.\d{1,3}){3}|\[[0-9a-f:.]+\]|(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*):\d{1,5})(?!\d|[.:]\d)/gi
export function HostPorts({ text }: { text: string }) {
  return text.split(hostPort).map((part, index) => index % 2 ? <span key={index} className="font-code">{part}</span> : part)
}
// Reading markers are visual, not part of the accessible heading name.
export function ReadingHeading({ as: Heading = 'h2', children, className = '', ...props }: ComponentProps<'h2'> & { as?: 'h2' | 'h3' | 'h4' | 'h5' | 'h6' }) {
  return <Heading {...props} className={`mt-5 mb-1.5 max-w-reading wrap-anywhere font-mono text-[1.1rem]/[1.4] font-medium ${className}`}><span aria-hidden="true" className="text-muted">{'## '}</span>{children}</Heading>
}

export const readingStyle = 'font-mono text-base/[1.6] wrap-anywhere'

const statusTone = {
  neutral: 'border-line-strong text-muted',
  good: 'border-positive text-positive',
  bad: 'border-danger text-danger',
  warn: 'border-orange text-orange',
}

export function StatusBadge({ tone = 'neutral', subdued, children, ...semantics }: Pick<ComponentProps<'span'>, 'role' | 'aria-live'> & {
  tone?: keyof typeof statusTone; subdued?: boolean; children: ReactNode
}) {
  if (children == null || children === '') return null
  return <span {...semantics} className={`inline-block box-border shrink-0 max-w-full wrap-break-word whitespace-normal border px-2 py-[.05rem] font-mono text-2xs/[1.5] font-medium ${statusTone[subdued ? 'neutral' : tone]}`}>{children}</span>
}

type FactRows = readonly (readonly [label: string, value: ReactNode])[]

export function Facts({ rows, className = '' }: { rows: FactRows; className?: string }) {
  const shown = rows.filter(([, value]) => value != null)
  if (!shown.length) return null
  return <dl className={`facts grid grid-cols-[repeat(auto-fit,minmax(min(100%,13rem),1fr))] gap-px p-px my-5 font-mono wrap-anywhere ${className}`}>
    {shown.map(([label, value]) => <div key={label} className="min-w-0 px-[.8rem] py-[.55rem] outline outline-line-strong">
      <dt className="text-2xs/[1.4] text-muted">{label}</dt><dd className="mt-[.15rem] text-sm/[1.4]">{value}</dd>
    </div>)}
  </dl>
}

const noteTone = {
  neutral: 'border-muted text-muted',
  tip: 'border-positive text-positive',
  warn: 'border-orange text-orange',
  danger: 'border-danger text-danger',
}

export function Note({ tone = 'neutral', label, children, className = '', ...semantics }: Pick<ComponentProps<'div'>, 'role' | 'aria-live'> & {
  tone?: keyof typeof noteTone; label?: string; children: ReactNode; className?: string
}) {
  if (!label && (children == null || children === '')) return null
  return <div {...semantics} className={`${readingStyle} my-5 box-border min-w-0 max-w-reading border-l-[3px] bg-stripe px-4 py-[.7rem] ${noteTone[tone]} ${className}`}>
    {label && <div className="mb-1 text-xs/[1.4] font-medium uppercase tracking-[.06em]">{label}</div>}
    <div className="text-fg [&>:first-child]:mt-0 [&>:last-child]:mb-0">{children}</div>
  </div>
}

// A bounded measurement, not task progress. Callers name the measurement and set its thresholds.
export function Meter({ value, max = 100, warn = max * .75, danger = max * .9, label }: {
  value: number; max?: number; warn?: number; danger?: number; label: string
}) {
  if (!Number.isFinite(value) || !Number.isFinite(max) || max <= 0) return null
  const bounded = Math.max(0, Math.min(value, max))
  const fill = bounded >= danger ? 'bg-danger' : bounded >= warn ? 'bg-orange' : 'bg-positive'
  return <span role="meter" aria-label={label} aria-valuemin={0} aria-valuemax={max} aria-valuenow={bounded} className="block h-[.6rem] w-full min-w-0 bg-selected forced-colors:border">
    <span className={`block h-full ${fill} forced-colors:bg-[Highlight]`} style={{ width: `${bounded / max * 100}%` }} />
  </span>
}
