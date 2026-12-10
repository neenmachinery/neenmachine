import { Checkbox as BaseCheckbox } from '@base-ui/react/checkbox'
import { Combobox as BaseCombobox } from '@base-ui/react/combobox'
import { Menu as BaseMenu } from '@base-ui/react/menu'
import { Popover as BasePopover } from '@base-ui/react/popover'
import { Radio as BaseRadio } from '@base-ui/react/radio'
import { RadioGroup as BaseRadioGroup } from '@base-ui/react/radio-group'
import { Select as BaseSelect } from '@base-ui/react/select'
import { Tooltip as BaseTooltip } from '@base-ui/react/tooltip'
import { Children, type ComponentProps, isValidElement, type KeyboardEvent, lazy, type ReactElement, type ReactNode, type RefObject, Suspense, useEffect, useId, useRef } from 'react'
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

const check = <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M3.5 8.5 6.5 11.5 12.5 4.5" /></svg>
const cross = <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="m4.5 4.5 7 7m0-7-7 7" /></svg>
const caret = <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="m5 6 3 3 3-3" /></svg>

function OptionCopy({ option }: { option: ChoiceOption }) {
  return <>{option.icon && <span className="choice-icon">{option.icon}</span>}<span className="choice-copy"><span>{option.label}</span>{option.hint && <span className="choice-hint">{option.hint}</span>}</span></>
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
  return <BaseSelect.Item value={option.value} disabled={option.disabled} className="choice-option">
    <BaseSelect.ItemIndicator className="choice-check" keepMounted>{check}</BaseSelect.ItemIndicator>
    <BaseSelect.ItemText render={<span className="choice-item-text" />}><OptionCopy option={option} /></BaseSelect.ItemText>
  </BaseSelect.Item>
}

function SelectItems({ options }: { options: ChoiceOption[] }) {
  if (!options.length) return <div className="choice-empty">no options</div>
  const runs: ChoiceOption[][] = []
  for (const option of options) {
    const run = runs.at(-1)
    if (run && run[0].group === option.group) run.push(option)
    else runs.push([option])
  }
  return runs.map((run) => run[0].group
    ? <BaseSelect.Group key={`group-${run[0].value}`}><BaseSelect.GroupLabel className="choice-group-label">{run[0].group}</BaseSelect.GroupLabel>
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
      <BaseSelect.Trigger className="choice-trigger" data-ui="choice-trigger" data-active={active || undefined} aria-labelledby={`${id}-label ${id}-value`}>
        <span id={`${id}-label`} className="choice-trigger-label">{label}</span><BaseSelect.Value id={`${id}-value`} className="choice-value">{selected ? selected.group ? `${selected.group} ${selected.label}` : selected.label : placeholder ?? 'choose…'}</BaseSelect.Value>
        <BaseSelect.Icon className="choice-caret">{caret}</BaseSelect.Icon>
      </BaseSelect.Trigger>
      <BaseSelect.Portal>
        <DismissLayer of={BaseSelect.Backdrop} />
        <BaseSelect.Positioner className="choice-positioner" sideOffset={4} align="start" alignItemWithTrigger={false} collisionPadding={8}>
          <BaseSelect.Popup className="choice-popup" data-fit={fit || undefined}>
            <BaseSelect.List className="choice-list" onKeyDownCapture={skipDisabled}><SelectItems options={options} /></BaseSelect.List>
          </BaseSelect.Popup>
        </BaseSelect.Positioner>
      </BaseSelect.Portal>
    </BaseSelect.Root>
  )
}

function ComboItem({ option, index, count }: { option: ChoiceOption; index?: number; count?: number }) {
  return <BaseCombobox.Item index={index} value={option} disabled={option.disabled} className="choice-option" data-action={option.action || undefined}
    aria-setsize={count} aria-posinset={index === undefined ? undefined : index + 1}>
    <BaseCombobox.ItemIndicator className="choice-check">{check}</BaseCombobox.ItemIndicator>
    <OptionCopy option={option} />
  </BaseCombobox.Item>
}

function ComboList({ listRef, empty = 'no options' }: { listRef?: RefObject<VirtuosoHandle | null>; empty?: string }) {
  const options = BaseCombobox.useFilteredItems<ChoiceOption>()
  return <>
    <BaseCombobox.Empty className="choice-empty">{empty}</BaseCombobox.Empty>
    <BaseCombobox.List className="choice-list">
      {listRef && options.length > 0 ? <Suspense fallback={<div className="choice-empty" role="status">loading options…</div>}>
        <VirtualChoiceRows ref={listRef} className="choice-virtual"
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
    <div className="choice-field">
      <label htmlFor={id} className="choice-field-label">{label}</label>
      <BaseCombobox.InputGroup className="choice-input-group">
        {/* Inline (the palette) focuses on mount, so keys typed as the dialog opens are not lost before its own focus step. */}
        <BaseCombobox.Input id={id} className="choice-input" data-ui="choice-input" placeholder={placeholder} autoComplete="off" spellCheck={false} autoFocus={inline} enterKeyHint={enterKeyHint} />
        {onClear && <button type="button" className="choice-input-clear" aria-label={`clear ${label}`} onMouseDown={(event) => event.preventDefault()} onClick={onClear}>{cross}</button>}
        {!inline && <BaseCombobox.Trigger className="choice-input-trigger" aria-label={`open ${label}`}>{caret}</BaseCombobox.Trigger>}
      </BaseCombobox.InputGroup>
    </div>
    {inline ? list : <BaseCombobox.Portal>
      <BaseCombobox.Positioner className="choice-positioner" sideOffset={4} align="start">
        <BaseCombobox.Popup className={`choice-popup ${popupClassName}`}>{list}</BaseCombobox.Popup>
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
  return <Backdrop className="choice-backdrop" onPointerDown={swallowTap} />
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

function MenuFrame({ label, trigger, note, finalFocus, children }: { label: string; trigger: ReactElement; note?: ReactNode; finalFocus?: BaseMenu.Popup.Props['finalFocus']; children: ReactNode }) {
  const noteId = useId()
  const closable = useClosable()
  return <BaseMenu.Root {...closable}>
    <BaseMenu.Trigger render={trigger} />
    <BaseMenu.Portal>
      <DismissLayer of={BaseMenu.Backdrop} />
      <BaseMenu.Positioner className="choice-positioner" sideOffset={4} align="start">
        <BaseMenu.Popup finalFocus={finalFocus} className="choice-popup choice-menu" aria-label={label} aria-describedby={note ? noteId : undefined}>
          {children}
          {note && <p id={noteId} className="choice-menu-note">{note}</p>}
        </BaseMenu.Popup>
      </BaseMenu.Positioner>
    </BaseMenu.Portal>
  </BaseMenu.Root>
}

// Each child (a button, or a link) is one item. `note` is quiet text under the items (metadata), not an item; it
// describes the menu, so screen readers read it too.
export function Menu({ label, trigger, note, finalFocus, children }: { label: string; trigger: ReactElement; note?: ReactNode; finalFocus?: BaseMenu.Popup.Props['finalFocus']; children: ReactNode }) {
  return <MenuFrame label={label} trigger={trigger} note={note} finalFocus={finalFocus}>
    {Children.map(children, (child) => isValidElement<{ disabled?: boolean }>(child) && (child.type === 'a'
      ? <BaseMenu.LinkItem className="choice-option choice-menu-item" render={child} />
      : <BaseMenu.Item className="choice-option choice-menu-item" render={child} nativeButton disabled={child.props.disabled} />))}
  </MenuFrame>
}

// The values after one option is checked or unchecked, in option order.
const toggled = (options: ChoiceOption[], values: string[], changed: string, checked: boolean) =>
  options.map(({ value }) => value).filter((value) => value === changed ? checked : values.includes(value))

// A multi-choice filter: checkbox items that stay open while you pick.
export function CheckMenu({ label, trigger, options, values, onValuesChange }: {
  label: string; trigger: ReactElement; options: ChoiceOption[]; values: string[]; onValuesChange: (values: string[]) => void
}) {
  return <MenuFrame label={label} trigger={trigger}>
    {options.map((option) => <BaseMenu.CheckboxItem key={option.value} className="choice-option choice-menu-item" closeOnClick={false}
      checked={values.includes(option.value)} disabled={option.disabled}
      onCheckedChange={(checked) => onValuesChange(toggled(options, values, option.value, checked))}>
      <span className="choice-menu-box"><BaseMenu.CheckboxItemIndicator className="choice-box-mark">{check}</BaseMenu.CheckboxItemIndicator></span>
      <OptionCopy option={option} />
    </BaseMenu.CheckboxItem>)}
  </MenuFrame>
}

// The same multi-choice inline: a fieldset of checkboxes, where a menu has no room (a phone sheet).
export function CheckGroup({ label, options, values, onValuesChange }: {
  label: string; options: ChoiceOption[]; values: string[]; onValuesChange: (values: string[]) => void
}) {
  return <fieldset className="choice-fieldset"><legend>{label}</legend><div className="choice-fieldset-items">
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
      <BasePopover.Positioner className="choice-positioner" side={side} sideOffset={4} align="start" collisionPadding={8}>
        <BasePopover.Popup className="choice-popup choice-pop" aria-label={label} initialFocus={initialFocusId ? () => document.getElementById(initialFocusId) : undefined} finalFocus={() => {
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
  checked: boolean
  indeterminate?: boolean
  onCheckedChange: (checked: boolean) => void
  label: ReactNode
  disabled?: boolean
}) {
  return <label className="choice-check-label"><BaseCheckbox.Root className="choice-box" data-ui="choice-box" checked={checked} indeterminate={indeterminate}
    onCheckedChange={onCheckedChange} disabled={disabled}><BaseCheckbox.Indicator className="choice-box-mark">{check}</BaseCheckbox.Indicator>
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
  return <fieldset className="choice-fieldset"><legend id={legendId}>{label}</legend><BaseRadioGroup aria-labelledby={legendId} className="choice-fieldset-items" value={value}
    onValueChange={onValueChange} disabled={disabled}>{options.map((option) => <label className="choice-check-label" key={option.value}>
      <BaseRadio.Root className="choice-box choice-radio" data-ui="choice-radio" value={option.value} disabled={option.disabled}>
        <BaseRadio.Indicator className="choice-radio-mark" />
      </BaseRadio.Root><span>{option.label}</span>
    </label>)}</BaseRadioGroup></fieldset>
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
      <BaseTooltip.Trigger render={children} delay={300} disabled={disabled} />
      <BaseTooltip.Portal>
        <BaseTooltip.Positioner className="choice-positioner tooltip-positioner" side={placement} sideOffset={7}>
          <BaseTooltip.Popup className="choice-tooltip" role="tooltip"><span>{content}</span>{shortcut && <span className="choice-tooltip-shortcut">{shortcut}</span>}</BaseTooltip.Popup>
        </BaseTooltip.Positioner>
      </BaseTooltip.Portal>
    </BaseTooltip.Root>
  )
}
