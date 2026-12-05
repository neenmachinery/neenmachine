import { type ReactNode, useState } from 'react'
import { LegacyMenu as Menu, type Option } from '../ui'
import { type ArcStatus, priorities, query, type Priority, type Status, statuses } from './tasksApi'

export const views = ['active', 'history', 'tickets', 'projects', 'docs'] as const
export type View = (typeof views)[number]
export const isTicketView = (view: View) => view !== 'projects' && view !== 'docs'
export const pageSize = 50
// The panel of `?id=new` is the create form of the current view; no project key, ticket key or doc id is "new".
export const NEW = 'new'

export const validLabel = (value: string) => value === '' || /^[a-z0-9][a-z0-9_-]{0,31}$/.test(value)

export const statusName = (status: string) => status.replace('_', ' ')
const list = (value: string | null, allowed: readonly string[]) => (value ?? '').split(',').filter((part) => allowed.includes(part))
export const arcValue = (value: string | null, view: View) => {
  if (value === 'none' && isTicketView(view) || value === NEW && view === 'projects') return value
  return /^[0-9a-f]{32}$/.test(value ?? '') ? value! : ''
}

// The URL is the source of truth for the queue and its filters.
export function readFilters(params: URLSearchParams) {
  const view = views.find((name) => name === params.get('view')) ?? 'active'
  const project = (params.get('project') ?? '').trim().toUpperCase()
  return {
    view,
    project,
    status: list(params.get('status'), statuses) as Status[],
    priority: list(params.get('priority'), priorities) as Priority[],
    labels: params.getAll('label').filter(Boolean),
    arc: arcValue(params.get('arc'), view),
    q: params.get('q') ?? '',
    archived: params.get('archived') === 'all',
  }
}
export type Filters = ReturnType<typeof readFilters>

// Match ViewFilter.list_query(): repeated labels, comma lists, and no view parameter for all tickets.
export function ticketListPath({ project, status, priority, labels, arc, q, view }: Filters) {
  const params = new URLSearchParams(query({ project, status: status.join(','), priority: priority.join(',') }))
  for (const label of labels.filter(validLabel)) params.append('label', label)
  for (const [name, value] of Object.entries({ arc, q, view: view === 'active' || view === 'history' ? view : '' })) {
    if (value) params.set(name, value)
  }
  params.set('limit', String(pageSize))
  return `/tickets?${params}`
}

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
const parseLabels = (value: string) => value ? value.split(',').map((label) => label.trim()) : []
const validLabels = (labels: string[]) => labels.length <= 20 && labels.every((label) => label && validLabel(label))
export function LabelFilter({ value, onChange }: { value: string[]; onChange: (labels: string[]) => void }) {
  const text = value.join(', ')
  const [invalid, setInvalid] = useState(!validLabels(value))
  return <>
    <input className="input tasks-label-filter" type="search" aria-label="label" placeholder="label" defaultValue={text}
      aria-invalid={invalid || undefined} aria-describedby={invalid ? 'tasks-label-error' : undefined}
      autoComplete="off" spellCheck={false} onChange={(event) => { if (validLabels(parseLabels(event.currentTarget.value))) setInvalid(false) }}
      onBlur={(event) => {
        const labels = parseLabels(event.currentTarget.value)
        if (!validLabels(labels)) setInvalid(true)
        else if (labels.join(', ') !== text) onChange(labels)
      }}
      onKeyDown={(event) => event.key === 'Enter' && event.currentTarget.blur()} />
    {invalid && <p className="alert tasks-label-error" id="tasks-label-error" role="alert">
      labels must start with a letter or number and use only lowercase letters, numbers, _ or - (32 max each). separate up to 20 labels with commas.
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
