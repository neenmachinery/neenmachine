import { keepPreviousData, useInfiniteQuery, useQuery } from '@tanstack/react-query'
import { type ReactNode, useState } from 'react'
import { type ChoiceOption, Combobox, LegacyMenu as Menu, type Option } from '../ui'
import { type Arc, type ArcStatus, priorities, type Priority, type Project, type Status, statuses } from './tasksApi'
import { arcQuery, arcsQuery, projectQuery, projectsQuery } from './tasksEntities'

export const views = ['projects', 'tickets', 'docs'] as const
export type View = (typeof views)[number]
export const pageSize = 50
// The panel of `?id=new` is the create form of the current view; no project key, ticket key or doc id is "new".
export const NEW = 'new'

export const validLabel = (value: string) => value === '' || /^[a-z0-9][a-z0-9_-]{0,31}$/.test(value)

export const statusName = (status: string) => status.replace('_', ' ')
const list = (value: string | null, allowed: readonly string[]) => (value ?? '').split(',').filter((part) => allowed.includes(part))
export const arcValue = (value: string | null, view: View) => {
  if (value === 'none' && view === 'tickets' || value === NEW && view === 'projects') return value
  return /^[0-9a-f]{32}$/.test(value ?? '') ? value! : ''
}

// The page state in the URL. An unknown view opens tickets, the daily view of all active projects.
export function readFilters(params: URLSearchParams) {
  const view = views.find((name) => name === params.get('view')) ?? 'tickets'
  const project = (params.get('project') ?? '').trim().toUpperCase()
  return {
    view,
    project,
    status: list(params.get('status'), statuses) as Status[],
    priority: list(params.get('priority'), priorities) as Priority[],
    label: params.get('label') ?? '',
    arc: view === 'tickets' && !project ? '' : arcValue(params.get('arc'), view),
    q: params.get('q') ?? '',
    archived: params.get('archived') === 'all',
  }
}
export type Filters = ReturnType<typeof readFilters>

// Status glyphs in the Linear shapes; the group heading and the panel say the status in words.
const stroke = { fill: 'none', stroke: 'currentColor', strokeWidth: 1.5, strokeLinecap: 'round', strokeLinejoin: 'round' } as const
const statusGlyphs: Record<Status, [string, ReactNode]> = {
  backlog: ['grey', <circle cx="8" cy="8" r="5.5" {...stroke} strokeDasharray="2 2.3" />],
  todo: ['grey', <circle cx="8" cy="8" r="5.5" {...stroke} />],
  in_progress: ['yellow', <><circle cx="8" cy="8" r="5.5" {...stroke} /><path d="M8 4.5a3.5 3.5 0 0 1 0 7Z" fill="currentColor" /></>],
  done: ['indigo', <><circle cx="8" cy="8" r="6.25" fill="currentColor" /><path d="M5.5 8.25 7.25 10l3.25-3.5" {...stroke} stroke="var(--bg)" /></>],
  canceled: ['grey', <><circle cx="8" cy="8" r="6.25" fill="currentColor" /><path d="M6 6l4 4M10 6l-4 4" {...stroke} stroke="var(--bg)" /></>],
}
export function StatusGlyph({ status }: { status: Status }) {
  const [tone, shape] = statusGlyphs[status]
  return <svg className={`glyph ${tone}`} viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">{shape}</svg>
}
export function ArcStatusGlyph({ status }: { status: ArcStatus }) {
  const mapped: Record<ArcStatus, Status> = { planned: 'todo', active: 'in_progress', done: 'done', canceled: 'canceled' }
  return <StatusGlyph status={mapped[status]} />
}

export const statusOptions: Option[] = statuses.map((value) => ({ value, label: statusName(value), icon: <StatusGlyph status={value} /> }))
export const priorityOptions: Option[] = priorities.map((value) => ({ value, label: value === 'none' ? 'no priority' : value }))
export const plural = (count: number, word: string) => `${count} ${word}${count === 1 ? '' : 's'}`
export function LabelFilter({ value, onChange }: { value: string; onChange: (label: string) => void }) {
  const [invalid, setInvalid] = useState(!validLabel(value))
  return <>
    <input className="input tasks-label-filter" type="search" aria-label="label" placeholder="label" defaultValue={value}
      aria-invalid={invalid || undefined} aria-describedby={invalid ? 'tasks-label-error' : undefined}
      autoComplete="off" spellCheck={false} onChange={(event) => { if (validLabel(event.currentTarget.value)) setInvalid(false) }}
      onBlur={(event) => {
        const label = event.currentTarget.value
        if (!validLabel(label)) setInvalid(true)
        else if (label !== value) onChange(label)
      }}
      onKeyDown={(event) => event.key === 'Enter' && event.currentTarget.blur()} />
    {invalid && <p className="alert tasks-label-error" id="tasks-label-error" role="alert">
      label must start with a letter or number and use only lowercase letters, numbers, _ or - (32 max)
    </p>}
  </>
}

// A multi-choice filter: a menu of checkboxes; the button names the chosen values.
export function Choices({ label, all, value, onChange }: { label: string; all: Option[]; value: string[]; onChange: (value: string[]) => void }) {
  const names = all.filter((option) => value.includes(option.value)).map((option) => option.label)
  return (
    <Menu label={`filter by ${label}`} text={names.length ? `${label}: ${names.join(', ')}` : `any ${label}`}>
      {() => (
        <fieldset className="tasks-choices">
          <legend className="sr-only">{label}</legend>
          {all.map((option) => (
            <label className="menu-row" key={option.value}>
              <input type="checkbox" checked={value.includes(option.value)}
                onChange={(event) => onChange(all.map(({ value }) => value).filter((item) => (item === option.value ? event.target.checked : value.includes(item))))} />
              {option.icon}<span className="menu-label">{option.label}</span>
            </label>
          ))}
        </fieldset>
      )}
    </Menu>
  )
}

// The text typed into a picker. It shows the chosen option until the reader types; `q` is what the server is asked.
function usePickerText(value: string, chosen?: string) {
  const [typed, setTyped] = useState<{ value: string; text: string | null }>({ value, text: null })
  const text = typed.value === value ? typed.text : null
  // Closing with no option chosen (Enter on no match, Escape while the popup is open, blur) clears the input: show the chosen label again.
  const setQuery = (text: string, { reason }: { reason: string }) => setTyped({ value, text: reason === 'input-clear' ? null : text })
  return { query: text ?? chosen ?? '', setQuery, q: text === null || text === chosen ? '' : text.trim() }
}
// Unfiltered: the fixed options, the server's in its order, then the chosen one so the picker keeps showing it.
// While the reader types, the server's matches come first (Enter picks the first), then fixed or chosen ones whose label matches.
function pickerOptions(q: string, fixed: ChoiceOption[], found: ChoiceOption[], chosen?: ChoiceOption) {
  const matches = ({ label }: ChoiceOption) => label.toLowerCase().includes(q.toLowerCase())
  const extra = chosen && ![...fixed, ...found].some(({ value }) => value === chosen.value) ? [chosen] : []
  return q ? [...found, ...[...fixed, ...extra].filter(matches)] : [...fixed, ...found, ...extra]
}

const projectOption = ({ key, name, archived }: Project): ChoiceOption => ({ value: key, label: archived ? `${name} (archived)` : name, hint: key })
// Active projects, found by key or name as the reader types; a chosen archived project (a direct link) stays shown.
export function ProjectPicker({ value, all, placeholder, onValueChange }: { value: string; all?: string; placeholder: string; onValueChange: (key: string) => void }) {
  const project = useQuery({ ...projectQuery(value), enabled: !!value }).data
  const chosen = value ? (project ? projectOption(project) : { value, label: value }) : all ? { value: '', label: all } : undefined
  const text = usePickerText(value, chosen?.label)
  const found = useInfiniteQuery({ ...projectsQuery(text.q, false), placeholderData: keepPreviousData }).data?.pages[0]?.items ?? []
  return <Combobox label="project" value={value} placeholder={placeholder} onValueChange={onValueChange} query={text.query} onQueryChange={text.setQuery}
    options={pickerOptions(text.q, all ? [{ value: '', label: all }] : [], found.map(projectOption), chosen)} />
}

const arcOption = ({ id, title, status }: Pick<Arc, 'id' | 'title' | 'status'>): ChoiceOption => ({ value: id, label: title, hint: statusName(status) })
// A project's arcs, found by title as the reader types, after the fixed choices (all arcs, unassigned).
export function ArcPicker({ project, value, fixed, onValueChange }: { project: string; value: string; fixed: ChoiceOption[]; onValueChange: (arc: string) => void }) {
  const arc = useQuery({ ...arcQuery(value), enabled: /^[0-9a-f]{32}$/.test(value) }).data
  const chosen = fixed.find((option) => option.value === value) ?? (arc ? arcOption(arc) : undefined)
  const text = usePickerText(value, chosen?.label)
  const found = useQuery({ ...arcsQuery(project, text.q), placeholderData: keepPreviousData }).data?.items ?? []
  return <Combobox label="arc" value={value} placeholder="search arcs" onValueChange={onValueChange} query={text.query} onQueryChange={text.setQuery}
    options={pickerOptions(text.q, fixed, found.map(arcOption), chosen)} />
}
