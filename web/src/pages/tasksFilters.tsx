import { type ReactNode, useState } from 'react'
import { LegacyMenu as Menu, type Option } from '../ui'
import { type ArcStatus, priorities, type Priority, type Status, statuses } from './tasksApi'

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
