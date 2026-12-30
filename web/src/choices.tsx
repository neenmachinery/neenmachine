import { Checkbox as BaseCheckbox } from '@base-ui/react/checkbox'
import { Combobox as BaseCombobox } from '@base-ui/react/combobox'
import { Menu as BaseMenu } from '@base-ui/react/menu'
import { Popover as BasePopover } from '@base-ui/react/popover'
import { Radio as BaseRadio } from '@base-ui/react/radio'
import { RadioGroup as BaseRadioGroup } from '@base-ui/react/radio-group'
import { Select as BaseSelect } from '@base-ui/react/select'
import { Tooltip as BaseTooltip } from '@base-ui/react/tooltip'
import { Children, type ComponentProps, Fragment, isValidElement, type KeyboardEvent, lazy, type ReactElement, type ReactNode, type RefObject, Suspense, useEffect, useId, useRef } from 'react'
import type { VirtuosoHandle } from 'react-virtuoso'
import { focusInModal } from './Dialog'

const VirtualChoiceRows = lazy(() => import('react-virtuoso').then(({ Virtuoso }) => ({ default: Virtuoso<ChoiceOption> })))

export type ChoiceOption = {
  value: string
  label: string
  hint?: ReactNode
  icon?: ReactNode
  disabled?: boolean
  action?: boolean // an action row (show more, retry), styled apart from the values
  // A Select shows a heading where the group changes, and the trigger names the group with the value.
  group?: string
}

const focus = 'outline-none outline-offset-(--focus-ring-offset) focus-visible:[outline:var(--focus-ring-width)_solid_var(--color-fg)] forced-colors:focus-visible:[outline-color:Highlight]'
const target = 'min-w-target-pointer min-h-target-pointer pointer-coarse:min-w-target-coarse pointer-coarse:min-h-target-coarse'
const disabled = 'data-[disabled]:cursor-not-allowed data-[disabled]:text-muted forced-colors:data-[disabled]:text-[GrayText]'
const flat = 'box-border rounded-control bg-transparent touch-manipulation'
const hover = '[@media(hover:hover)_and_(pointer:fine)]:not-data-[disabled]:hover:underline not-data-[disabled]:active:underline'
const optionStyle = `choice-option ${flat} ${focus} ${target} ${disabled} ${hover} flex items-center gap-[7px] px-2 py-[6px] cursor-default select-none data-[highlighted]:not-data-[disabled]:text-fg data-[highlighted]:not-data-[disabled]:underline [.palette_&]:data-[highlighted]:not-data-[disabled]:bg-selected data-[selected]:not-data-[disabled]:text-fg data-[action]:mt-1 data-[action]:font-medium`
const indicatorStyle = 'choice-check flex w-[14px] shrink-0 text-fg invisible [[data-selected]>&]:visible [[data-highlighted]>&]:visible [.palette_&]:hidden'
const menuItemStyle = `${optionStyle} choice-menu-item w-full justify-between text-inherit [font:inherit] no-underline data-[popup-open]:not-data-[disabled]:text-fg data-[popup-open]:not-data-[disabled]:underline [&.danger]:text-danger disabled:opacity-35 aria-disabled:opacity-35 forced-colors:aria-disabled:opacity-100`
const menuSeparatorStyle = 'choice-menu-separator m-1 border-0 border-t border-line-soft'
const positionerStyle = 'choice-positioner z-(--layer-popup) outline-none'
const popupStyle = 'choice-popup box-border min-w-[min(var(--anchor-width,12rem),calc(100vw-16px))] max-w-[min(28rem,calc(100vw-16px))] data-[fit]:max-w-[min(20rem,calc(100vw-16px))] max-h-[min(22.5rem,var(--available-height))] overflow-auto has-[>.choice-list]:max-h-none has-[>.choice-list]:overflow-hidden border-0 rounded-control bg-canvas text-fg [box-shadow:var(--shadow-pop)] outline-none'
// The local cover hides the scroll cue once the last option is in view; inset the scroll cue horizontally by 1px per
// edge and overdraw the local cover so fractional widths/positions cannot clip the local layer short of the cue layer.
const scrollCue = '[background:linear-gradient(var(--color-canvas),var(--color-canvas))_-1px_bottom/calc(100%_+_2px)_16px_no-repeat_local,linear-gradient(transparent,color-mix(in_srgb,var(--color-fg)_14%,transparent))_center_bottom/calc(100%_-_2px)_16px_no-repeat_scroll,var(--color-canvas)]'
const menuPopupStyle = `${popupStyle} choice-menu ${scrollCue} max-h-(--available-height) p-1 overscroll-contain`
const listStyle = `choice-list max-h-[min(22.5rem,var(--available-height))] overflow-y-auto overscroll-contain p-1 [.choice-popup>&]:box-border [.choice-popup>&]:max-h-[min(calc(7.5*var(--spacing-target-pointer)+8px),var(--available-height))] pointer-coarse:[.choice-popup>&]:max-h-[min(calc(7.5*var(--spacing-target-coarse)+8px),var(--available-height))] ${scrollCue} [.palette_&]:max-h-[min(22rem,50dvh)] pointer-coarse:[.palette_&]:max-h-[min(26rem,60dvh)]`
const boxStyle = `choice-box ${flat} ${focus} ${disabled} ${hover} grid size-target-pointer pointer-coarse:size-target-coarse shrink-0 place-items-center p-0 text-fg`
const markerStyle = 'inline-block w-[3ch] shrink-0 whitespace-pre font-sans text-xs font-medium forced-colors:forced-color-adjust-none forced-colors:text-[CanvasText] forced-colors:[[data-disabled]>&]:text-[GrayText]'
const labelStyle = `choice-check-label ${target} flex items-center gap-2 cursor-default touch-manipulation [&>span:not(.choice-box)]:flex [&>span:not(.choice-box)]:items-center [&>span:not(.choice-box)]:gap-[7px]`
const fieldsetStyle = 'choice-fieldset m-0 min-w-0 border-0 p-0 [&_legend]:mb-1 [&_legend]:font-medium'
const inputButtonStyle = `${flat} ${focus} ${hover} ${disabled} absolute grid size-target-pointer pointer-coarse:size-target-coarse place-items-center p-0 text-muted`

const check = <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" className="fill-none stroke-current stroke-[1.5] [stroke-linecap:round] [stroke-linejoin:round]"><path d="M3.5 8.5 6.5 11.5 12.5 4.5" /></svg>
const cross = <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" className="fill-none stroke-current stroke-[1.5] [stroke-linecap:round]"><path d="m4.5 4.5 7 7m0-7-7 7" /></svg>
const caret = <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" className="fill-current"><path d="m5 6 3 3 3-3" /></svg>

function OptionCopy({ option }: { option: ChoiceOption }) {
  return <>{option.icon && <span className="choice-icon flex shrink-0 [.palette_&]:text-muted">{option.icon}</span>}<span className="choice-copy flex min-w-0 flex-1 flex-wrap items-baseline justify-between gap-x-3 gap-y-0 [&>span:first-child]:wrap-anywhere"><span>{option.label}</span>{option.hint && <span className="choice-hint max-w-full truncate text-muted text-2xs [&_.failed]:text-danger [&_.failed]:font-medium">{option.hint}</span>}</span></>
}

// The arrow keys, Home and End skip disabled options, like a native select. (Base UI keeps them reachable.)
function skipDisabled(event: KeyboardEvent<HTMLElement>) {
  const step = ({ ArrowDown: 1, ArrowUp: -1, Home: 1, End: -1 } as Record<string, number>)[event.key]
  const options = [...event.currentTarget.querySelectorAll<HTMLElement>('[role="option"]')]
  if (!step || !options.some(option => option.hasAttribute('data-disabled'))) return
  event.preventDefault()
  event.stopPropagation()
  const from = event.key === 'Home' ? -1 : event.key === 'End' ? options.length : options.indexOf(document.activeElement as HTMLElement)
  for (let at = from + step; at >= 0 && at < options.length; at += step) {
    if (!options[at].hasAttribute('data-disabled')) return options[at].focus()
  }
}

function SelectItem({ option }: { option: ChoiceOption }) {
  return <BaseSelect.Item value={option.value} disabled={option.disabled} data-primitive="" className={optionStyle}>
    <BaseSelect.ItemIndicator className={indicatorStyle} keepMounted>{check}</BaseSelect.ItemIndicator>
    <BaseSelect.ItemText render={<span className="choice-item-text flex min-w-0 flex-1 items-baseline justify-between gap-3" />}><OptionCopy option={option} /></BaseSelect.ItemText>
  </BaseSelect.Item>
}

function SelectItems({ options }: { options: ChoiceOption[] }) {
  if (!options.length) return <div className="choice-empty p-3 text-muted empty:p-0">no options</div>
  const runs: ChoiceOption[][] = []
  for (const option of options) {
    const run = runs.at(-1)
    if (run && run[0].group === option.group) run.push(option)
    else runs.push([option])
  }
  return runs.map((run) => run[0].group
    ? <BaseSelect.Group key={`group-${run[0].value}`}><BaseSelect.GroupLabel className="choice-group-label px-2 pt-2 pb-1 text-muted font-sans text-2xs font-medium">{run[0].group}</BaseSelect.GroupLabel>
      {run.map((option) => <SelectItem key={option.value} option={option} />)}</BaseSelect.Group>
    : run.map((option) => <SelectItem key={option.value} option={option} />))
}

// `fit`: the list starts at the trigger's width and grows only for a long label (up to 20rem), so labels are never cut.
// `active`: a filter whose value narrows the list (not its default), so the trigger is marked.
export function Select({ label, value, options, onValueChange, placeholder, disabled = false, fit = false, active = false }: {
  label: string
  value: string
  options: ChoiceOption[]
  onValueChange: (value: string) => void
  placeholder?: string
  disabled?: boolean
  fit?: boolean
  active?: boolean
}) {
  const id = useId()
  const closable = useClosable()
  if (options.length > 100) return <Combobox label={label} value={value} options={options} onValueChange={onValueChange} placeholder={placeholder} disabled={disabled} />
  const selected = options.find((option) => option.value === value)
  return (
    <BaseSelect.Root {...closable} items={options} value={selected?.value ?? null} onValueChange={(next) => next !== null && next !== selected?.value && onValueChange(next)} disabled={disabled}>
      <BaseSelect.Trigger data-primitive="" className={`choice-trigger ${flat} ${focus} ${target} ${disabled} ${hover} relative inline-flex items-center justify-between gap-[6px] px-[9px] py-[6px] pointer-coarse:py-0 font-sans text-xs text-inherit cursor-default data-[active]:text-fg data-[active]:font-medium data-[popup-open]:underline [.activity_&]:min-w-0`} data-ui="choice-trigger" data-active={active || undefined} aria-labelledby={`${id}-label ${id}-value`}>
        <span id={`${id}-label`} className="choice-trigger-label text-muted">{label}</span><BaseSelect.Value id={`${id}-value`} className="choice-value min-w-0 truncate">{selected ? selected.group ? `${selected.group} ${selected.label}` : selected.label : placeholder ?? 'choose…'}</BaseSelect.Value>
        <BaseSelect.Icon className="choice-caret flex shrink-0 text-muted">{caret}</BaseSelect.Icon>
      </BaseSelect.Trigger>
      <BaseSelect.Portal>
        <DismissLayer of={BaseSelect.Backdrop} />
        <BaseSelect.Positioner data-primitive="" className={positionerStyle} sideOffset={4} align="start" alignItemWithTrigger={false} collisionPadding={8}>
          <BaseSelect.Popup data-primitive="" className={popupStyle} data-fit={fit || undefined}>
            <BaseSelect.List className={listStyle} onKeyDownCapture={skipDisabled}><SelectItems options={options} /></BaseSelect.List>
          </BaseSelect.Popup>
        </BaseSelect.Positioner>
      </BaseSelect.Portal>
    </BaseSelect.Root>
  )
}

function ComboItem({ option, index, count }: { option: ChoiceOption; index?: number; count?: number }) {
  return <BaseCombobox.Item index={index} value={option} disabled={option.disabled} data-primitive="" className={optionStyle} data-action={option.action || undefined}
    aria-setsize={count} aria-posinset={index === undefined ? undefined : index + 1}>
    <BaseCombobox.ItemIndicator className={indicatorStyle}>{check}</BaseCombobox.ItemIndicator>
    <OptionCopy option={option} />
  </BaseCombobox.Item>
}

function ComboList({ listRef, empty = 'no options' }: { listRef?: RefObject<VirtuosoHandle | null>; empty?: string }) {
  const options = BaseCombobox.useFilteredItems<ChoiceOption>()
  return <>
    <BaseCombobox.Empty className="choice-empty p-3 text-muted empty:p-0">{empty}</BaseCombobox.Empty>
    <BaseCombobox.List className={listStyle}>
      {listRef && options.length > 0 ? <Suspense fallback={<div className="choice-empty p-3 text-muted empty:p-0" role="status">loading options…</div>}>
        <VirtualChoiceRows ref={listRef} className="choice-virtual h-[min(22.5rem,var(--available-height))]"
          style={{ height: `min(${options.length * 44}px, 19rem, var(--available-height, 50dvh))` }} data={options}
          computeItemKey={(_, option) => option.value} overscan={160}
          itemContent={(index, option) => <ComboItem option={option} index={index} count={options.length} />} />
      </Suspense>
        : options.map((option, index) => <ComboItem key={option.value} option={option} index={listRef ? index : undefined} />)}
    </BaseCombobox.List>
  </>
}

function ComboField({ label, placeholder, inline, listRef, popupClassName = '', empty, onClear, enterKeyHint }: {
  label: string; placeholder: string; inline?: boolean; listRef?: RefObject<VirtuosoHandle | null>; popupClassName?: string
  empty?: string; onClear?: () => void; enterKeyHint?: 'search'
}) {
  const id = useId()
  const list = <ComboList listRef={listRef} empty={empty} />
  return <>
    <div className="choice-field inline-flex flex-col gap-[3px] [.palette_&]:block">
      <label htmlFor={id} className="choice-field-label font-sans text-2xs font-medium [.palette_&]:sr-only">{label}</label>
      <BaseCombobox.InputGroup className={`choice-input-group ${flat} ${target} ${disabled} relative isolate inline-flex items-center [.palette_&]:w-[calc(100%-2*var(--focus-space))] [.palette_&]:m-(--focus-space)`}>
        {/* Inline (the palette) focuses on mount, so keys typed as the dialog opens are not lost before its own focus step. */}
        <BaseCombobox.Input data-primitive="" id={id} className={`choice-input border-0 ${flat} ${focus} ${disabled} h-target-pointer pointer-coarse:h-target-coarse min-w-0 w-full pl-[9px] pr-target-pointer pointer-coarse:pr-target-coarse [.choice-input-group:has(.choice-input-clear)_&]:pr-[calc(2*var(--spacing-target-pointer))] pointer-coarse:[.choice-input-group:has(.choice-input-clear)_&]:pr-[calc(2*var(--spacing-target-coarse))] py-0 font-sans text-base pointer-coarse:text-input-touch text-inherit placeholder:text-muted [.palette_&]:h-12 [.palette_&]:text-(length:--text-base)`} data-ui="choice-input" placeholder={placeholder} autoComplete="off" spellCheck={false} autoFocus={inline} enterKeyHint={enterKeyHint} />
        {onClear && <button data-primitive="" type="button" className={`choice-input-clear ${inputButtonStyle} right-target-pointer pointer-coarse:right-target-coarse`} aria-label={`clear ${label}`} onMouseDown={(event) => event.preventDefault()} onClick={onClear}>{cross}</button>}
        {!inline && <BaseCombobox.Trigger data-primitive="" className={`choice-input-trigger ${inputButtonStyle} right-0 data-[popup-open]:text-fg`} aria-label={`open ${label}`}>{caret}</BaseCombobox.Trigger>}
      </BaseCombobox.InputGroup>
    </div>
    {inline ? list : <BaseCombobox.Portal>
      <BaseCombobox.Positioner data-primitive="" className={positionerStyle} sideOffset={4} align="start">
        <BaseCombobox.Popup data-primitive="" className={`${popupStyle} ${popupClassName}`}>{list}</BaseCombobox.Popup>
      </BaseCombobox.Positioner>
    </BaseCombobox.Portal>}
  </>
}

// Base UI's change details: why a value, query or open state changes, and how a caller can stop it.
type ChangeDetails = { reason: string; cancel: () => void; allowPropagation: () => void }
type ComboProps = {
  label: string; options: ChoiceOption[]; virtualizeAfter?: number; disabled?: boolean
  query?: string; onQueryChange?: (query: string, details: ChangeDetails) => void
}

function useCombo({ options, virtualizeAfter = 100, query, onQueryChange, disabled }: ComboProps) {
  const listRef = useRef<VirtuosoHandle>(null)
  const closable = useClosable()
  const virtualized = options.length > virtualizeAfter
  return {
    listRef: virtualized ? listRef : undefined,
    root: {
      ...closable,
      items: options, virtualized, disabled, inputValue: query, onInputValueChange: onQueryChange,
      isItemEqualToValue: (option: ChoiceOption, current: ChoiceOption) => option.value === current.value,
      onItemHighlighted: (_: ChoiceOption | undefined, { index, reason }: { index: number; reason: string }) => {
        if (virtualized && index >= 0 && reason !== 'pointer') {
          queueMicrotask(() => listRef.current?.scrollIntoView({ index }))
        }
      },
    },
  }
}

// `popupClassName` styles one list's options (the publish dialog's two-line file results). `empty` names an empty list
// (a server search names its pending state); `onClear`, when set, adds a clear button.
// `onOpenChange` follows the list opening and closing (with Base UI's reason); `details.cancel()` in `onValueChange`
// keeps the list open and the value unchanged (an action row such as `show more`).
export function Combobox({ value, onValueChange, placeholder = 'search…', inline, popupClassName, empty, onClear, onOpenChange, enterKeyHint, ...props }: ComboProps & {
  value: string; onValueChange: (value: string, details: ChangeDetails) => void; placeholder?: string; inline?: boolean; popupClassName?: string
  empty?: string; onClear?: () => void; onOpenChange?: (open: boolean, details: ChangeDetails) => void; enterKeyHint?: 'search'
}) {
  const { root, listRef } = useCombo(props)
  return <BaseCombobox.Root {...root} value={props.options.find((option) => option.value === value) ?? null}
    onOpenChange={(open, details) => { root.onOpenChange(open); onOpenChange?.(open, details) }}
    inline={inline} open={inline || undefined}
    // A caller that owns the query (the palette, a server search) also owns the filtering.
    filteredItems={props.onQueryChange ? props.options : undefined}
    // Inline (the palette): Enter always has a visible target, from the moment it opens.
    // shortcut: 'always' is typed only on Autocomplete in Base UI 1.9.0, but ComboboxRoot passes it through; recheck on upgrade (the interaction sweep asserts it).
    autoHighlight={(inline ? 'always' : true) as boolean}
    onValueChange={(option, details) => { if (option) onValueChange(option.value, details) }}>
    <ComboField label={props.label} placeholder={placeholder} inline={inline} listRef={listRef} popupClassName={popupClassName} empty={empty} onClear={onClear} enterKeyHint={enterKeyHint} />
  </BaseCombobox.Root>
}

export function MultiSelect({ values, onValuesChange, summary, ...props }: ComboProps & {
  values: string[]; onValuesChange: (values: string[]) => void; summary: string
}) {
  const { root, listRef } = useCombo(props)
  const selected = props.options.filter((option) => values.includes(option.value))
  return <BaseCombobox.Root {...root} multiple value={selected}
    onValueChange={(next) => onValuesChange(next.map((option) => option.value))}>
    <ComboField label={props.label} placeholder={values.length ? `${summary}: ${values.length} selected` : `choose ${summary}…`} listRef={listRef} />
  </BaseCombobox.Root>
}

// Open lists, menus and popovers, so the palette can close them through Base UI's own close action before it opens.
const openPopups = new Set<RefObject<{ close: () => void } | null>>()
export function closePopups() { for (const actions of openPopups) actions.current?.close() }
export const popupsOpen = () => openPopups.size > 0
export function useClosable() {
  const actionsRef = useRef<{ close: () => void; unmount: () => void }>(null)
  useEffect(() => () => void openPopups.delete(actionsRef), [])
  return { actionsRef, onOpenChange: (open: boolean) => void (open ? openPopups.add(actionsRef) : openPopups.delete(actionsRef)) }
}

// The dismiss layer of a modal popup (a Select list, a Menu, a Popover): a fixed layer on the popup token, under the
// popup and above every layer a trigger can live in (page, header, top bar, sheet, dialog), so the press that closes
// the popup only closes it and never presses what is under it.
export function DismissLayer({ of: Backdrop }: { of: typeof BaseSelect.Backdrop | typeof BaseMenu.Backdrop | typeof BasePopover.Backdrop }) {
  return <Backdrop className="choice-backdrop fixed inset-0 z-(--layer-popup)" onPointerDown={swallowTap} />
}

// The whole tap on the layer only closes: WebKit's touch adjustment can send its mouse events and click to the nearest
// option a few px away, which would pick it. They are dropped, up to the tap's click, unless they hit the layer itself;
// a dropped click still closes the list, as a tap on the layer does. A press with no click (a cancelled touch, a swipe,
// a right-click) ends at the next press, its cancel or a key, so it never eats the user's next click or key activation.
// The cancel end covers a click with no press or key after a cancelled touch, such as an assistive-tech activation.
const tapEvents = ['mousedown', 'mouseup', 'click']
const endEvents = ['pointerdown', 'pointercancel', 'keydown']
function swallowTap() {
  const swallow = (event: Event) => {
    if (event.type === 'click') done()
    if ((event.target as Element).closest?.('.choice-backdrop')) return
    event.preventDefault()
    event.stopImmediatePropagation()
    if (event.type === 'click') closePopups()
  }
  const done = () => {
    clearTimeout(timer)
    for (const type of tapEvents) window.removeEventListener(type, swallow, true)
    for (const type of endEvents) window.removeEventListener(type, done, true)
  }
  for (const type of tapEvents) window.addEventListener(type, swallow, true)
  for (const type of endEvents) window.addEventListener(type, done, true)
  // A press that ends with neither (a drag off the window) stops swallowing soon.
  const timer = setTimeout(done, 1000)
}

function MenuPopup({ label, note, finalFocus, children }: { label: string; note?: ReactNode; finalFocus?: BaseMenu.Popup.Props['finalFocus']; children: ReactNode }) {
  const noteId = useId()
  return <BaseMenu.Positioner data-primitive="" className={positionerStyle} sideOffset={4} align="start">
    <BaseMenu.Popup data-primitive="" finalFocus={finalFocus} className={menuPopupStyle} aria-label={label} aria-describedby={note ? noteId : undefined}>
      {children}
      {note && <p id={noteId} className="choice-menu-note m-[4px_0_0] px-2 pt-[6px] pb-1 text-muted text-2xs wrap-anywhere">{note}</p>}
    </BaseMenu.Popup>
  </BaseMenu.Positioner>
}

function MenuFrame({ label, trigger, note, finalFocus, onOpenChangeComplete, children }: {
  label: string; trigger: ReactElement; note?: ReactNode
  finalFocus?: BaseMenu.Popup.Props['finalFocus']; onOpenChangeComplete?: BaseMenu.Root.Props['onOpenChangeComplete']; children: ReactNode
}) {
  const closable = useClosable()
  return <BaseMenu.Root {...closable} highlightItemOnHover={false} onOpenChangeComplete={onOpenChangeComplete}>
    <BaseMenu.Trigger render={trigger} />
    <BaseMenu.Portal>
      <DismissLayer of={BaseMenu.Backdrop} />
      <MenuPopup label={label} note={note} finalFocus={finalFocus}>{children}</MenuPopup>
    </BaseMenu.Portal>
  </BaseMenu.Root>
}

type MenuItemProps = Omit<BaseMenu.Item.Props, 'className'> & { className?: string }
function MenuItem({ className, ...props }: MenuItemProps) {
  return <BaseMenu.Item data-primitive="" {...props} className={className ? `${menuItemStyle} ${className}` : menuItemStyle} />
}

function MenuSeparator({ className }: { className?: string }) {
  return <BaseMenu.Separator data-primitive="" className={className ? `${menuSeparatorStyle} ${className}` : menuSeparatorStyle} />
}

type MenuSubmenuProps = {
  label: string
  trigger: ReactNode
  note?: ReactNode
  disabled?: boolean
  openOnHover?: boolean
  children: ReactNode
}

function MenuSubmenu({ label, trigger, note, disabled = false, openOnHover = false, children }: MenuSubmenuProps) {
  return <BaseMenu.SubmenuRoot highlightItemOnHover={false}>
    <BaseMenu.SubmenuTrigger data-primitive="" className={menuItemStyle} openOnHover={openOnHover} disabled={disabled}>
      <span className="choice-value min-w-0 truncate">{trigger}</span>
      <span className="choice-caret flex shrink-0 text-muted" aria-hidden="true">›</span>
    </BaseMenu.SubmenuTrigger>
    <BaseMenu.Portal>
      <MenuPopup label={label} note={note}>{renderMenuChildren(children)}</MenuPopup>
    </BaseMenu.Portal>
  </BaseMenu.SubmenuRoot>
}

function renderMenuChildren(children: ReactNode): ReactNode {
  return Children.map(children, (child) => {
    if (!isValidElement<{ disabled?: boolean; children?: ReactNode }>(child)) return child
    if (child.type === Fragment) return renderMenuChildren(child.props.children)
    if (child.type === MenuItem || child.type === MenuSeparator || child.type === MenuSubmenu) return child
    if (child.type === 'a') return <BaseMenu.LinkItem data-primitive="" className={menuItemStyle} render={child} />
    if (child.type === 'button' || typeof child.type === 'function' || (typeof child.type === 'object' && child.type !== null)) {
      return <BaseMenu.Item data-primitive="" className={menuItemStyle} render={child} nativeButton disabled={child.props.disabled} />
    }
    return child
  })
}

type MenuProps = {
  label: string
  trigger: ReactElement
  note?: ReactNode
  finalFocus?: BaseMenu.Popup.Props['finalFocus']
  onOpenChangeComplete?: BaseMenu.Root.Props['onOpenChangeComplete']
  children: ReactNode
}

// Each child (a button, a link, or Menu.Item / Menu.Separator / Menu.Submenu) composes inside one shared popup and
// keyboard/pointer owner. `note` is quiet text under the items (metadata), not an item; screen readers read it too.
function MenuRoot({ label, trigger, note, finalFocus, onOpenChangeComplete, children }: MenuProps) {
  return <MenuFrame label={label} trigger={trigger} note={note} finalFocus={finalFocus} onOpenChangeComplete={onOpenChangeComplete}>
    {renderMenuChildren(children)}
  </MenuFrame>
}

export const Menu = Object.assign(MenuRoot, {
  Item: MenuItem,
  Separator: MenuSeparator,
  Submenu: MenuSubmenu,
})

// The values after one option is checked or unchecked, in option order.
const toggled = (options: ChoiceOption[], values: string[], changed: string, checked: boolean) =>
  options.map(({ value }) => value).filter((value) => value === changed ? checked : values.includes(value))

// A multi-choice filter: checkbox items that stay open while you pick.
export function CheckMenu({ label, trigger, options, values, onValuesChange }: {
  label: string; trigger: ReactElement; options: ChoiceOption[]; values: string[]; onValuesChange: (values: string[]) => void
}) {
  return <MenuFrame label={label} trigger={trigger}>
    {options.map((option) => <BaseMenu.CheckboxItem key={option.value} data-primitive="" className={menuItemStyle} closeOnClick={false}
      checked={values.includes(option.value)} disabled={option.disabled}
      onCheckedChange={(checked) => onValuesChange(toggled(options, values, option.value, checked))}>
      <span aria-hidden="true" className={`${markerStyle} [[data-checked]>&]:hidden`}>[ ]</span>
      <span aria-hidden="true" className={`${markerStyle} [:not([data-checked])>&]:hidden`}>[x]</span>
      <OptionCopy option={option} />
    </BaseMenu.CheckboxItem>)}
  </MenuFrame>
}

// The same multi-choice inline: a fieldset of checkboxes, where a menu has no room (a phone sheet).
export function CheckGroup({ label, options, values, onValuesChange }: {
  label: string; options: ChoiceOption[]; values: string[]; onValuesChange: (values: string[]) => void
}) {
  return <fieldset className={fieldsetStyle}><legend>{label}</legend><div className="choice-fieldset-items grid gap-[2px]">
    {options.map((option) => <Checkbox key={option.value} checked={values.includes(option.value)} disabled={option.disabled}
      onCheckedChange={(checked) => onValuesChange(toggled(options, values, option.value, checked))} label={<OptionCopy option={option} />} />)}
  </div></fieldset>
}

// Content that is not a list of choices (a short form, a note, a command to copy, the shortcut list). `close()`
// returns focus to the trigger; `close(to)` sends it to the element `to` finds as the popup goes (the row a form made),
// scrolled into view (Base UI focuses it without scrolling). `initialFocusId` is the id of the control that takes focus on open, for
// every input type (Base UI focuses the popup itself on touch). A function `trigger` gets the trigger props, so the
// caller can wrap its button (in a Tooltip).
export function Popover({ label, trigger, side = 'bottom', initialFocusId, children }: {
  label: string; trigger: NonNullable<ComponentProps<typeof BasePopover.Trigger>['render']>; side?: 'top' | 'bottom'
  initialFocusId?: string; children: (close: (to?: () => HTMLElement | null) => void) => ReactNode
}) {
  const closable = useClosable()
  const focusTo = useRef<() => HTMLElement | null>(undefined)
  const close = (to?: () => HTMLElement | null) => {
    focusTo.current = to
    closable.actionsRef.current?.close()
  }
  return <BasePopover.Root {...closable} modal onOpenChange={(open) => {
    if (open) focusTo.current = undefined
    closable.onOpenChange(open)
  }}>
    <BasePopover.Trigger render={trigger} />
    <BasePopover.Portal>
      <DismissLayer of={BasePopover.Backdrop} />
      <BasePopover.Positioner data-primitive="" className={positionerStyle} side={side} sideOffset={4} align="start" collisionPadding={8}>
        <BasePopover.Popup data-primitive="" className={`${popupStyle} choice-pop min-w-[min(16rem,calc(100vw-16px))] p-[10px] text-(length:--text-xs) wrap-anywhere [&_p]:m-[0_0_8px] [&>p:last-child]:m-0 [&_.input]:min-w-0 [&_.input]:max-w-full`} aria-label={label} initialFocus={initialFocusId ? () => document.getElementById(initialFocusId) : undefined} finalFocus={() => {
          // Closed by another layer that took focus (the palette, through closePopups): focus stays there.
          if (focusInModal()) return false
          const to = focusTo.current?.()
          to?.scrollIntoView({ block: 'nearest' })
          return to ?? true
        }}>{children(close)}</BasePopover.Popup>
      </BasePopover.Positioner>
    </BasePopover.Portal>
  </BasePopover.Root>
}

export function Checkbox({ checked, onCheckedChange, label, disabled = false, indeterminate }: {
  indeterminate?: boolean
  checked: boolean
  onCheckedChange: (checked: boolean) => void
  label: ReactNode
  disabled?: boolean
}) {
  return <label className={labelStyle}><BaseCheckbox.Root data-primitive="" className={boxStyle} data-ui="choice-box" checked={checked} indeterminate={indeterminate}
    onCheckedChange={onCheckedChange} disabled={disabled}><span aria-hidden="true" className={`${markerStyle} [[data-checked]>&]:hidden [[data-indeterminate]>&]:hidden`}>[ ]</span>
    <span aria-hidden="true" className={`${markerStyle} [[data-unchecked]>&]:hidden [[data-indeterminate]>&]:hidden`}>[x]</span>
    <span aria-hidden="true" className={`${markerStyle} [:not([data-indeterminate])>&]:hidden`}>[-]</span>
  </BaseCheckbox.Root><span>{label}</span></label>
}

export function RadioGroup({ label, value, options, onValueChange, disabled = false }: {
  label: string
  value: string
  options: ChoiceOption[]
  onValueChange: (value: string) => void
  disabled?: boolean
}) {
  const legendId = useId()
  return <fieldset className={fieldsetStyle}><legend id={legendId}>{label}</legend><BaseRadioGroup aria-labelledby={legendId} className="choice-fieldset-items grid gap-[2px]" value={value}
    onValueChange={onValueChange} disabled={disabled}>{options.map((option) => <label className={labelStyle} key={option.value}>
      <BaseRadio.Root data-primitive="" className={`${boxStyle} choice-radio`} data-ui="choice-radio" value={option.value} disabled={option.disabled}>
        <span aria-hidden="true" className={`${markerStyle} [[data-checked]>&]:hidden`}>( )</span>
        <span aria-hidden="true" className={`${markerStyle} [[data-unchecked]>&]:hidden`}>(*)</span>
      </BaseRadio.Root><span>{option.label}</span>
    </label>)}</BaseRadioGroup></fieldset>
}

// One shared timing owner for a related tooltip family (such as the shell rail): first hover waits 300ms,
// while moving to an adjacent trigger within 400ms hands off immediately with Base UI's instant phase.
export function TooltipGroup({ children }: { children: ReactNode }) {
  return <BaseTooltip.Provider delay={300} timeout={400}>{children}</BaseTooltip.Provider>
}

export function Tooltip({ content, shortcut, placement = 'top', disabled = false, children }: {
  content: ReactNode
  shortcut?: ReactNode
  placement?: 'top' | 'bottom' | 'left' | 'right'
  disabled?: boolean
  children: ReactElement
}) {
  return (
    <BaseTooltip.Root>
      <BaseTooltip.Trigger render={children} disabled={disabled} />
      <BaseTooltip.Portal>
        <BaseTooltip.Positioner className={`${positionerStyle} tooltip-positioner pointer-coarse:hidden`} side={placement} sideOffset={7}>
          <BaseTooltip.Popup data-primitive="" className={`choice-tooltip flex gap-2 px-[7px] py-1 border-0 rounded-control bg-canvas text-fg [box-shadow:var(--shadow-pop)] text-(length:--text-2xs) whitespace-nowrap origin-(--transform-origin) [transition:transform_140ms_ease-out,opacity_120ms_ease-out] data-[starting-style]:opacity-0 data-[ending-style]:opacity-0 data-[starting-style]:[transform:scale(.97)] data-[ending-style]:[transform:scale(.97)] data-[instant]:[transition:none] motion-reduce:[transition:opacity_80ms_ease-out] motion-reduce:data-[starting-style]:transform-none motion-reduce:data-[ending-style]:transform-none`} role="tooltip"><span>{content}</span>{shortcut && <span className="choice-tooltip-shortcut text-muted">{shortcut}</span>}</BaseTooltip.Popup>
        </BaseTooltip.Positioner>
      </BaseTooltip.Portal>
    </BaseTooltip.Root>
  )
}
