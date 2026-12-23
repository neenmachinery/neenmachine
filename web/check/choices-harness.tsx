import { useEffect, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { CheckMenu, Checkbox, closePopups, Combobox, Menu, MultiSelect, popupsOpen, RadioGroup, Select, Tooltip, TooltipGroup, type ChoiceOption } from '../src/choices'
import { Button, expandedTrigger, IconButton, Input, Segmented } from '../src/ui'
import { Dialog } from '../src/Dialog'
import '../src/app.css'

const params = new URLSearchParams(location.search)
const count = Number(params.get('count') ?? 12)
const disabled = params.has('disabled')
const long = params.has('long')
const options: ChoiceOption[] = Array.from({ length: count }, (_, index) => ({
  value: `option-${index.toString().padStart(5, '0')}`,
  label: long && index === 0 ? `a long option label ${'that stays readable '.repeat(18)}` : index === 2 ? 'zebra option' : `option ${index.toString().padStart(5, '0')}`,
  hint: index === 0 ? 'first choice' : undefined,
  disabled: disabled || index === 1,
}))

function Harness() {
  const [selected, setSelected] = useState(options[0]?.value ?? '')
  const [query, setQuery] = useState('')
  const [many, setMany] = useState<string[]>([])
  const [checked, setChecked] = useState(false)
  const [radio, setRadio] = useState('one')
  return <main style={{ maxWidth: 480, margin: '24px auto', display: 'grid', gap: 16 }}>
    <h1>choice primitive states</h1>
    <p data-loaded="true">loaded {count} choices</p>
    <Select label="select choice" value={selected} options={options} onValueChange={setSelected} disabled={disabled} />
    {/* A caller that owns the query also filters. */}
    <Combobox label="find choice" value={selected} options={options.filter((option) => option.label.toLowerCase().includes(query.trim().toLowerCase()))} onValueChange={setSelected} query={query} onQueryChange={setQuery} disabled={disabled} />
    <MultiSelect label="choose several" values={many} options={options} onValuesChange={setMany} summary="choices" disabled={disabled} />
    <Checkbox label="include archived" checked={checked} onCheckedChange={setChecked} disabled={disabled} />
    <RadioGroup label="display density" value={radio} options={[{ value: 'one', label: 'comfortable' }, { value: 'two', label: 'compact', disabled }]} onValueChange={setRadio} />
    <Menu label="more choices" trigger={<Button disabled={disabled}>more choices</Button>}>
      <button type="button">first action</button><button type="button">second action</button>
    </Menu>
    <Tooltip content="extra context"><Button>details</Button></Tooltip>
  </main>
}

// `?layers`: a Select and a Menu in each app layer (page, sticky header, phone top bar, dialog). Every press on a target counts in
// `window.presses`, so a sweep can tell whether the press that dismissed an open list also reached what is under it.
const presses: Record<string, number> = ((window as unknown as { presses: Record<string, number> }).presses = {})
const press = (name: string) => () => { presses[name] = (presses[name] ?? 0) + 1 }
const few = options.slice(0, 3)

function Layers() {
  const [value, setValue] = useState(few[0].value)
  const [dialog, setDialog] = useState(params.has('dialog'))
  return <div className="grid h-dvh grid-cols-[clamp(var(--sidebar-min),var(--sidebar-width),360px)_minmax(0,1fr)] [@media(max-width:700px)]:grid-cols-[minmax(0,1fr)] [@media(max-width:700px)]:grid-rows-[auto_minmax(0,1fr)]">
    <aside className="relative flex min-h-0 flex-col gap-[8px] bg-canvas [@media(width>700px)]:[padding:10px_10px_12px] [@media(width>700px)]:[border-right:1px_solid_var(--color-line-soft)] [@media(max-width:700px)]:z-(--layer-top-bar) [@media(max-width:700px)]:[border-bottom:1px_solid_var(--color-line-soft)] [@media(max-width:700px)]:[padding:calc(4px+env(safe-area-inset-top))_8px_4px_10px]"><div className="flex h-[32px] items-center justify-between pointer-coarse:h-(--spacing-target-coarse) [@media(max-width:700px)]:h-(--spacing-target-coarse)"><a href="#home" onClick={(event) => { event.preventDefault(); press('top bar')() }}>neenmachine</a></div></aside>
    <div className="min-h-0 min-w-0 overflow-auto scroll-pt-[calc(var(--header-height)+8px)]"><main className="box-border max-w-[60rem] px-[32px] pt-[24px] pb-[64px] [@media(max-width:700px)]:px-[16px] [@media(max-width:700px)]:pt-[16px] [@media(max-width:700px)]:pb-[48px]">
      <header className="page-header"><h1 data-loaded="true">layers</h1>
        <Menu label="page menu" trigger={<button type="button">page menu</button>}><button type="button" onClick={press('menu item')}>menu action</button></Menu>
        <button data-ui="button" type="button" onClick={press('header')}>publish page</button></header>
      <Select label="page choice" value={value} options={few} onValueChange={setValue} />
      <button type="button" style={{ display: 'block', width: '100%', height: 120, marginTop: 160 }} onClick={press('card')}>card</button>
    </main></div>
    <Dialog open={dialog} onOpenChange={setDialog} title="dialog choice">{(cancel) =>
      <div style={{ display: 'flex', alignItems: 'center', gap: 16 }}>{cancel}<Select label="dialog select" value={value} options={few} onValueChange={setValue} />
        <Menu label="dialog menu" trigger={<button type="button">dialog menu</button>}><button type="button" onClick={press('menu item')}>menu action</button></Menu></div>}
    </Dialog>
  </div>
}

function StateGallery() {
  const [dialog, setDialog] = useState(false)
  const [failed, setFailed] = useState(false)
  const [busy, setBusy] = useState(false)
  const [toggle, setToggle] = useState(false)
  const [mode, setMode] = useState('list')
  const [selected, setSelected] = useState(few[0].value)
  const [checks, setChecks] = useState([few[0].value])
  return <main style={{ maxWidth: 540, margin: '16px auto', padding: '0 12px', display: 'grid', gap: 8 }}>
    <h1>control states</h1>
    <div className="actions">
      <Button data-state-case="secondary">secondary</Button><Button className="ghost">ghost</Button>
      <Button disabled={disabled}>disabled action</Button><IconButton aria-label="inspect">+</IconButton>
      <Button className="toggle" aria-pressed={toggle} onClick={() => setToggle(!toggle)}>toggle</Button>
    </div>
    <Input aria-label="action field" placeholder="type here" />
    <Segmented label="layout" name="layout" options={[{value: 'list', label: 'list'}, {value: 'grid', label: 'grid'}]} value={mode} onChange={setMode} />
    <Select active label="gallery select" value={selected} options={few} onValueChange={setSelected} />
    <Combobox label="gallery combobox" value={selected} options={few} onValueChange={setSelected} />
    <div style={{display: 'flex', flexWrap: 'wrap', gap: 8}}>
      <Checkbox label="checked example" checked onCheckedChange={() => {}} disabled={disabled} />
      <Checkbox label="unchecked example" checked={false} onCheckedChange={() => {}} />
      <Checkbox label="mixed example" checked={false} indeterminate onCheckedChange={() => {}} />
    </div>
    <RadioGroup label="density" value="normal" options={[{value: 'normal', label: 'normal'}, {value: 'dense', label: 'dense'}]} onValueChange={() => {}} />
    <div className="actions">
      <CheckMenu label="gallery checks" trigger={<Button>gallery checks</Button>} options={few} values={checks} onValuesChange={setChecks} />
      <Menu label="gallery menu" trigger={<Button>gallery menu</Button>}><Button>menu action</Button></Menu>
      <Button onClick={() => setDialog(true)}>gallery dialog</Button>
      <Button busy={busy} data-state-case="busy" onClick={() => setBusy(false)}>loading action</Button><Button onClick={() => setBusy(!busy)}>toggle loading</Button>
    </div>
    <Dialog open={dialog} onOpenChange={setDialog} title="gallery dialog" busy={false}>{(cancel) => <>
      <Input aria-label="title" placeholder="title" /><Input aria-label="description" placeholder="description" />
      {failed && <p className="form-error" role="status">the write failed; retry</p>}
      <div className="actions">{cancel}<Button failed={failed} onClick={() => setFailed(!failed)}>retry</Button><Button className="primary">save</Button></div>
    </>}</Dialog>
  </main>
}

function Behaviors() {
  const [picked, setPicked] = useState('')
  const [composedAction, setComposedAction] = useState('')
  const [stayCount, setStayCount] = useState(0)
  const [menuCompletions, setMenuCompletions] = useState<string[]>([])
  const [paletteOpen, setPaletteOpen] = useState(false)
  const [paletteQuery, setPaletteQuery] = useState('')
  const paletteOpener = useRef<Element | null>(null)
  const widthParam = params.get('menuWidth') ?? '192.3px'
  const offsetParam = params.get('menuOffset') ?? '0.5px'
  const longItems = Array.from({ length: 28 }, (_, index) => `item ${String(index + 1).padStart(2, '0')}`)
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault()
        paletteOpener.current = (popupsOpen() ? document.querySelector(expandedTrigger) : null) ?? document.activeElement
        closePopups()
        setPaletteQuery('')
        setPaletteOpen(true)
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [])
  return <main style={{ maxWidth: 480, margin: '24px auto', padding: '0 16px', display: 'grid', gap: 16 }}>
    <h1 data-loaded="true">choice behaviors</h1>
    <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
      <TooltipGroup>
        <Tooltip content="first tool" shortcut={<kbd>a</kbd>}>
          <IconButton aria-label="first tool">A</IconButton>
        </Tooltip>
        <Tooltip content="second tool" shortcut={<kbd>b</kbd>}>
          <IconButton aria-label="second tool">B</IconButton>
        </Tooltip>
      </TooltipGroup>
      <Button>park pointer</Button>
    </div>
    <Menu label="long menu" trigger={<Button>long menu</Button>}>
      {longItems.map((label) => <button key={label} type="button" onClick={() => setPicked(label)}>{label}</button>)}
    </Menu>
    <output data-picked="">{picked}</output>
    <Menu label="composed menu" trigger={<Button>composed menu</Button>}
      onOpenChangeComplete={(open) => setMenuCompletions((log) => [...log, open ? 'open' : 'close'])}>
      <Menu.Item onClick={() => setComposedAction('primary')}>primary action</Menu.Item>
      <Menu.Separator />
      <Menu.Submenu label="saved view" trigger="saved view">
        <div className="px-2 py-[6px] text-muted">saved view</div>
        <Menu.Item onClick={() => setComposedAction('open saved view')}>open saved view</Menu.Item>
        <Menu.Item closeOnClick={false} onClick={() => setStayCount((count) => count + 1)}>stay in submenu</Menu.Item>
      </Menu.Submenu>
      <Menu.Item closeOnClick={false} onClick={() => setStayCount((count) => count + 1)}>retry loading</Menu.Item>
    </Menu>
    <output data-composed-action="">{composedAction}</output>
    <output data-stay-count="">{stayCount}</output>
    <output data-menu-completions="">{menuCompletions.join(',')}</output>
    <Dialog open={paletteOpen} onOpenChange={(open) => {
      setPaletteOpen(open)
      if (!open) {
        const opener = paletteOpener.current
        paletteOpener.current = null
        queueMicrotask(() => { if (opener instanceof HTMLElement && opener.isConnected) opener.focus() })
      }
    }} title="harness palette" className="palette" finalFocus={() => false}>
      {() => <Combobox label="palette query" inline value="" options={[{ value: 'one', label: 'one' }]} query={paletteQuery} onQueryChange={setPaletteQuery} onValueChange={() => setPaletteOpen(false)} />}
    </Dialog>
    <div style={{ paddingLeft: offsetParam }}>
      <Menu label="compact menu" trigger={<Button style={{ width: widthParam }}>compact menu</Button>}>
        <button type="button">alpha</button>
        <button type="button">beta</button>
        <button type="button">gamma</button>
      </Menu>
    </div>
  </main>
}

createRoot(document.getElementById('root')!).render(params.has('layers') ? <Layers /> : params.has('states') ? <StateGallery /> : params.has('behaviors') ? <Behaviors /> : <Harness />)
