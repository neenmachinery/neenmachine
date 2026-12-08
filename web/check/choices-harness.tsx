import { useState } from 'react'
import { createRoot } from 'react-dom/client'
import { Checkbox, Combobox, Menu, MultiSelect, RadioGroup, Select, Tooltip, type ChoiceOption } from '../src/choices'
import '../src/style.css'
import '../src/primitives.css'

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
  const [outside, setOutside] = useState(0)
  return <main style={{ maxWidth: 480, margin: '24px auto', display: 'grid', gap: 16 }}>
    <h1>choice primitive states</h1>
    <p data-loaded="true">loaded {count} choices</p>
    {/* Under an open select's popup's dismissing press: it must not count it. */}
    <button type="button" onClick={() => setOutside(outside + 1)}>outside presses {outside}</button>
    <Select label="select choice" value={selected} options={options} onValueChange={setSelected} disabled={disabled} />
    <Combobox label="find choice" value={selected} options={options} onValueChange={setSelected} query={query} onQueryChange={setQuery} disabled={disabled} />
    <MultiSelect label="choose several" values={many} options={options} onValuesChange={setMany} summary="choices" disabled={disabled} />
    <Checkbox label="include archived" checked={checked} onCheckedChange={setChecked} disabled={disabled} />
    <RadioGroup label="display density" value={radio} options={[{ value: 'one', label: 'comfortable' }, { value: 'two', label: 'compact', disabled }]} onValueChange={setRadio} />
    <Menu label="more choices" trigger={<button data-ui="button" type="button" disabled={disabled}>more choices</button>}>
      <button type="button">first action</button><button type="button">second action</button>
    </Menu>
    <Tooltip content="extra context"><button data-ui="button" type="button">details</button></Tooltip>
  </main>
}

createRoot(document.getElementById('root')!).render(<Harness />)
