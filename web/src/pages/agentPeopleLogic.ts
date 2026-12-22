// Pure validation, patch diffing, host-calendar date helpers, URL builders, and CAS conflict formatting
// for structured people and commitments in /agent?memory&view=people (NM-267 S4).
// All calendar arithmetic operates solely on server-provided host YYYY-MM-DD dates using Date.UTC;
// never guesses browser-local timezone or converts calendar dates through local browser offsets.
import { UnknownWrite } from '../api'
import {
  type CommitmentCreateInput,
  type CommitmentDirection,
  type CommitmentRecord,
  type CommitmentUpdatePatch,
  type DueSoonPersonAlert,
  MainRefusal,
  type PersonalSourceChannel,
  type PersonCreateInput,
  type PersonRecord,
  type PersonUpdatePatch,
} from './agentMainApi'

export const MAX_DISPLAY_NAME_CHARS = 120
export const MAX_DISPLAY_NAME_BYTES = 360
export const MAX_ALIAS_CHARS = 120
export const MAX_ALIAS_BYTES = 360
export const MAX_ALIASES = 10
export const MAX_SUMMARY_CHARS = 500
export const MAX_SUMMARY_BYTES = 1500
export const MAX_SEARCH_CHARS = 120
export const MIN_BIRTHDAY_YEAR = 1900
export const MAX_BIRTHDAY_YEAR = 2100
export const MIN_CONTACT_INTERVAL_DAYS = 7
export const MAX_CONTACT_INTERVAL_DAYS = 730
export const MIN_SNOOZE_DAYS = 1
export const MAX_SNOOZE_DAYS = 365

export const MONTH_SHORT = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'] as const
export const MONTH_LONG = [
  'January', 'February', 'March', 'April', 'May', 'June',
  'July', 'August', 'September', 'October', 'November', 'December',
] as const

export const RETAINED_STORES_SUMMARY =
  'zeta saved memory entries and version history, conversation transcripts, sent message outbox rows, activity traces, and older SQLite backups'

export type MemoryView = 'saved' | 'people' | 'pipeline'

export function parseMemoryView(params: URLSearchParams): MemoryView {
  const requested = params.get('memory')
  const viewParam = params.get('view')
  if (requested === 'people' || viewParam === 'people') return 'people'
  if (requested === 'pipeline' || requested === 'log' || requested === 'prompt' || viewParam === 'pipeline') return 'pipeline'
  return 'saved'
}

export function memoryUrl(options: {
  view: MemoryView
  group?: string | null
  person?: string | null
  q?: string | null
}): string {
  if (options.view === 'pipeline') return '/agent?memory=pipeline'
  if (options.view === 'saved') {
    const group = options.group?.trim()
    return group ? `/agent?memory&${new URLSearchParams({ group }).toString()}` : '/agent?memory'
  }
  const extra = new URLSearchParams({ view: 'people' })
  if (options.person) extra.set('person', options.person)
  if (options.q?.trim()) extra.set('q', options.q.trim())
  return `/agent?memory&${extra.toString()}`
}

const DATE_RE = /^(\d{4})-(\d{2})-(\d{2})$/
const TIME_RE = /^(\d{2}):(\d{2})$/

// Control/format/line-separator characters rejected by personal_manager._check_no_controls.
function hasForbiddenControl(value: string): boolean {
  for (let i = 0; i < value.length; i++) {
    const ch = value.charCodeAt(i)
    if (
      ch <= 0x1F
      || (ch >= 0x7F && ch <= 0x9F)
      || (ch >= 0x200B && ch <= 0x200F)
      || ch === 0x2028
      || ch === 0x2029
      || (ch >= 0x202A && ch <= 0x202E)
      || (ch >= 0x2060 && ch <= 0x206F)
      || ch === 0xFEFF
    ) {
      return true
    }
  }
  return false
}

export const utf8Bytes = (text: string) => new TextEncoder().encode(text).length
const pad2 = (n: number) => String(n).padStart(2, '0')

export function isValidCalendarDate(year: number, month: number, day: number): boolean {
  if (!Number.isInteger(year) || !Number.isInteger(month) || !Number.isInteger(day)) return false
  if (month < 1 || month > 12 || day < 1 || day > 31) return false
  const check = new Date(Date.UTC(year, month - 1, day))
  return check.getUTCFullYear() === year && check.getUTCMonth() === month - 1 && check.getUTCDate() === day
}

export function parseDateParts(raw: string): { year: number; month: number; day: number } | null {
  const match = DATE_RE.exec(raw.trim())
  if (!match) return null
  const year = Number(match[1])
  const month = Number(match[2])
  const day = Number(match[3])
  if (year < MIN_BIRTHDAY_YEAR || year > MAX_BIRTHDAY_YEAR) return null
  if (!isValidCalendarDate(year, month, day)) return null
  return { year, month, day }
}

export function parseTimeParts(raw: string): { hour: number; minute: number } | null {
  const match = TIME_RE.exec(raw.trim())
  if (!match) return null
  const hour = Number(match[1])
  const minute = Number(match[2])
  if (hour > 23 || minute > 59) return null
  return { hour, minute }
}

function dayNumber(year: number, month: number, day: number): number {
  return Math.floor(Date.UTC(year, month - 1, day) / 86_400_000)
}

function ymdDayNumber(ymd: string): number | null {
  const parts = parseDateParts(ymd)
  return parts ? dayNumber(parts.year, parts.month, parts.day) : null
}

export function addDaysToYmd(ymd: string, days: number): string {
  const parts = parseDateParts(ymd)
  if (!parts) return ''
  const next = new Date(Date.UTC(parts.year, parts.month - 1, parts.day + days))
  return `${next.getUTCFullYear()}-${pad2(next.getUTCMonth() + 1)}-${pad2(next.getUTCDate())}`
}

export function formatCalendarDate(ymd: string, hostToday?: string): string {
  const parts = parseDateParts(ymd)
  if (!parts) return ymd
  const base = `${MONTH_SHORT[parts.month - 1]} ${parts.day}`
  const refYear = hostToday ? parseDateParts(hostToday)?.year : undefined
  return refYear !== undefined && parts.year === refYear ? base : `${base}, ${parts.year}`
}

export function formatBirthday(
  month: number | null,
  day: number | null,
  year: number | null,
  long = false,
): string {
  if (month === null || day === null) return ''
  const name = (long ? MONTH_LONG : MONTH_SHORT)[month - 1]
  if (!name) return ''
  return year !== null ? `${name} ${day}, ${year}` : `${name} ${day}`
}

// Mirrors S3 default leap-day policy: Feb 29 maps to March 1 in non-leap years.
export function birthdayOccurrenceDay(month: number, day: number, year: number): { year: number; month: number; day: number } {
  if (isValidCalendarDate(year, month, day)) return { year, month, day }
  if (month === 2 && day === 29) return { year, month: 3, day: 1 }
  return { year, month, day }
}

export function daysUntilBirthday(month: number, day: number, hostToday: string): number | null {
  const todayParts = parseDateParts(hostToday)
  if (!todayParts) return null
  const todayNum = dayNumber(todayParts.year, todayParts.month, todayParts.day)
  let occ = birthdayOccurrenceDay(month, day, todayParts.year)
  let occNum = dayNumber(occ.year, occ.month, occ.day)
  if (occNum < todayNum) {
    occ = birthdayOccurrenceDay(month, day, todayParts.year + 1)
    occNum = dayNumber(occ.year, occ.month, occ.day)
  }
  return occNum - todayNum
}

export function birthdayUpcomingLabel(month: number | null, day: number | null, hostToday?: string): string | null {
  if (month === null || day === null || !hostToday) return null
  const days = daysUntilBirthday(month, day, hostToday)
  if (days === null || days > 14) return null
  if (days === 0) return 'birthday today'
  if (days === 1) return 'birthday tomorrow'
  return `birthday in ${days}d`
}

export function formatDuePersonAlert(alert: DueSoonPersonAlert): { tone: 'neutral' | 'warn'; label: string } {
  if (alert.kind === 'birthday') {
    const lead = alert.days_until === 0 ? 'birthday today'
      : alert.days_until === 1 ? 'birthday tomorrow'
      : `birthday in ${alert.days_until}d`
    const bday = formatBirthday(alert.birthday_month, alert.birthday_day, null)
    return { tone: alert.days_until <= 2 ? 'warn' : 'neutral', label: bday ? `${lead} · ${bday}` : lead }
  }
  if (alert.days_until <= 0) {
    const overdue = -alert.days_until
    return { tone: 'warn', label: overdue === 0 ? 'check-in due today' : `lapsed ${overdue}d` }
  }
  return { tone: 'neutral', label: `check-in in ${alert.days_until}d` }
}

export type CadenceStatus = {
  state: 'none' | 'waiting' | 'ok' | 'soon' | 'lapsed'
  label: string
  detail: string
  urgent: boolean
}

export function cadenceStatus(
  lastContactDate: string | null,
  intervalDays: number | null,
  hostToday?: string,
): CadenceStatus {
  if (intervalDays === null) {
    return { state: 'none', label: 'off (opt-in)', detail: 'opt-in contact reminders are off', urgent: false }
  }
  if (!lastContactDate) {
    return {
      state: 'waiting',
      label: `every ${intervalDays}d`,
      detail: `every ${intervalDays} days · reminders start after first recorded contact`,
      urgent: false,
    }
  }
  const lastNum = ymdDayNumber(lastContactDate)
  const todayNum = hostToday ? ymdDayNumber(hostToday) : null
  if (lastNum === null || todayNum === null) {
    return { state: 'ok', label: `every ${intervalDays}d`, detail: `every ${intervalDays} days`, urgent: false }
  }
  const diff = lastNum + intervalDays - todayNum
  if (diff <= 0) {
    const overdue = -diff
    const short = overdue === 0 ? 'check-in due today' : `lapsed ${overdue}d`
    return {
      state: 'lapsed',
      label: short,
      detail: overdue === 0 ? `every ${intervalDays} days · due today` : `every ${intervalDays} days · lapsed ${overdue}d ago`,
      urgent: true,
    }
  }
  if (intervalDays > 7 && diff <= 7) {
    return {
      state: 'soon',
      label: `check-in in ${diff}d`,
      detail: `every ${intervalDays} days · check-in in ${diff}d`,
      urgent: true,
    }
  }
  return {
    state: 'ok',
    label: `every ${intervalDays}d`,
    detail: `every ${intervalDays} days · next check-in in ${diff}d`,
    urgent: false,
  }
}

export type CommitmentScheduleInfo = {
  tone: 'neutral' | 'warn' | 'bad' | 'good'
  label: string
  secondary?: string
  urgent: boolean
}

export function commitmentScheduleInfo(
  commitment: Pick<CommitmentRecord, 'due_date' | 'review_on' | 'status'>,
  hostToday?: string,
): CommitmentScheduleInfo {
  if (commitment.status === 'completed') return { tone: 'good', label: 'completed', urgent: false }
  if (commitment.status === 'canceled') return { tone: 'neutral', label: 'canceled', urgent: false }
  const todayNum = hostToday ? ymdDayNumber(hostToday) : null
  if (commitment.due_date) {
    const dueNum = ymdDayNumber(commitment.due_date)
    const short = formatCalendarDate(commitment.due_date, hostToday)
    const secondary = commitment.review_on ? `review ${formatCalendarDate(commitment.review_on, hostToday)}` : undefined
    if (dueNum === null || todayNum === null) return { tone: 'neutral', label: `due ${short}`, secondary, urgent: false }
    const diff = dueNum - todayNum
    if (diff < 0) return { tone: 'bad', label: `overdue ${-diff}d · ${short}`, secondary, urgent: true }
    if (diff === 0) return { tone: 'warn', label: `due today · ${short}`, secondary, urgent: true }
    if (diff <= 7) return { tone: 'warn', label: `due in ${diff}d · ${short}`, secondary, urgent: true }
    return { tone: 'neutral', label: `due ${short}`, secondary, urgent: false }
  }
  if (commitment.review_on) {
    const revNum = ymdDayNumber(commitment.review_on)
    const short = formatCalendarDate(commitment.review_on, hostToday)
    if (revNum === null || todayNum === null) return { tone: 'neutral', label: `review ${short}`, urgent: false }
    const diff = revNum - todayNum
    if (diff < 0) return { tone: 'warn', label: `review overdue ${-diff}d · ${short}`, urgent: true }
    if (diff === 0) return { tone: 'warn', label: `review today · ${short}`, urgent: true }
    if (diff === 1) return { tone: 'neutral', label: `review tomorrow · ${short}`, urgent: true }
    if (diff <= 7) return { tone: 'neutral', label: `review in ${diff}d · ${short}`, urgent: false }
    return { tone: 'neutral', label: `review ${short}`, urgent: false }
  }
  return { tone: 'neutral', label: 'no date', urgent: false }
}

export function snoozeTargetDate(days: number, hostToday?: string): string {
  if (!hostToday) return ''
  return addDaysToYmd(hostToday, days)
}

export function directionLabel(direction: CommitmentDirection): string {
  return direction === 'operator_to_person' ? 'i promised them' : 'they promised me'
}

export function directionShortLabel(direction: CommitmentDirection): string {
  return direction === 'operator_to_person' ? 'i promised' : 'they promised'
}

export function sourceChannelLabel(channel: PersonalSourceChannel): string {
  if (channel === 'imessage') return 'iMessage'
  return channel
}

// ---- Person draft, validation, diffing, and exact-change descriptions --------------------------------------------
export type PersonDraft = {
  displayName: string
  aliasesText: string
  birthdayMonth: string
  birthdayDay: string
  birthdayYear: string
  lastContactDate: string
  contactIntervalDays: string
}

export function personToDraft(person?: PersonRecord): PersonDraft {
  return {
    displayName: person?.display_name ?? '',
    aliasesText: person ? person.aliases.join('\n') : '',
    birthdayMonth: person?.birthday_month != null ? String(person.birthday_month) : '',
    birthdayDay: person?.birthday_day != null ? String(person.birthday_day) : '',
    birthdayYear: person?.birthday_year != null ? String(person.birthday_year) : '',
    lastContactDate: person?.last_contact_date ?? '',
    contactIntervalDays: person?.contact_interval_days != null ? String(person.contact_interval_days) : '',
  }
}

export function parseAliasesText(raw: string): { ok: true; aliases: string[] } | { ok: false; error: string } {
  const lines = raw.replace(/\r\n/g, '\n').replace(/\r/g, '\n').split('\n')
  const cleaned: string[] = []
  const seen = new Set<string>()
  for (const line of lines) {
    if (hasForbiddenControl(line)) {
      return { ok: false, error: 'aliases contain unsupported control or invisible characters.' }
    }
    const trimmed = line.trim()
    if (!trimmed) continue
    if (trimmed.length > MAX_ALIAS_CHARS || utf8Bytes(trimmed) > MAX_ALIAS_BYTES) {
      return { ok: false, error: `each alias must be at most ${MAX_ALIAS_CHARS} characters (${MAX_ALIAS_BYTES} UTF-8 bytes).` }
    }
    const key = trimmed.toLocaleLowerCase()
    if (!seen.has(key)) {
      seen.add(key)
      cleaned.push(trimmed)
    }
  }
  if (cleaned.length > MAX_ALIASES) {
    return { ok: false, error: `at most ${MAX_ALIASES} aliases are allowed.` }
  }
  return { ok: true, aliases: cleaned }
}

function parseStrictInt(raw: string): number | null {
  const trimmed = raw.trim()
  if (!/^\d+$/.test(trimmed)) return null
  const value = Number(trimmed)
  return Number.isSafeInteger(value) ? value : null
}

type ValidatedPersonFields = {
  display_name: string
  aliases: string[]
  birthday_month: number | null
  birthday_day: number | null
  birthday_year: number | null
  last_contact_date: string
  contact_interval_days: number | null
}

function validateBirthdayDraft(
  monthRaw: string,
  dayRaw: string,
  yearRaw: string,
): { ok: true; month: number | null; day: number | null; year: number | null } | { ok: false; error: string } {
  if (!monthRaw && !dayRaw && !yearRaw) return { ok: true, month: null, day: null, year: null }
  if (!monthRaw || !dayRaw) return { ok: false, error: 'birthday month and day must be set together.' }
  const month = parseStrictInt(monthRaw)
  const day = parseStrictInt(dayRaw)
  if (month === null || month < 1 || month > 12) return { ok: false, error: 'birthday month must be between 1 and 12.' }
  if (day === null || day < 1 || day > 31) return { ok: false, error: 'birthday day must be between 1 and 31.' }
  let year: number | null = null
  if (yearRaw) {
    year = parseStrictInt(yearRaw)
    if (year === null || year < MIN_BIRTHDAY_YEAR || year > MAX_BIRTHDAY_YEAR) {
      return { ok: false, error: `birthday year must be between ${MIN_BIRTHDAY_YEAR} and ${MAX_BIRTHDAY_YEAR}.` }
    }
  }
  // Use leap year 2000 when year is omitted so Feb 29 is valid without a birth year.
  if (!isValidCalendarDate(year ?? 2000, month, day)) {
    return { ok: false, error: 'invalid calendar date for birthday.' }
  }
  return { ok: true, month, day, year }
}

function validatePersonFields(draft: PersonDraft): { ok: true; value: ValidatedPersonFields } | { ok: false; error: string } {
  if (hasForbiddenControl(draft.displayName)) {
    return { ok: false, error: 'display name contains unsupported control or invisible characters.' }
  }
  const displayName = draft.displayName.trim()
  if (!displayName) return { ok: false, error: 'display name is required.' }
  if (displayName.length > MAX_DISPLAY_NAME_CHARS || utf8Bytes(displayName) > MAX_DISPLAY_NAME_BYTES) {
    return { ok: false, error: `display name must be at most ${MAX_DISPLAY_NAME_CHARS} characters (${MAX_DISPLAY_NAME_BYTES} UTF-8 bytes).` }
  }

  const parsedAliases = parseAliasesText(draft.aliasesText)
  if (!parsedAliases.ok) return parsedAliases

  const bday = validateBirthdayDraft(draft.birthdayMonth.trim(), draft.birthdayDay.trim(), draft.birthdayYear.trim())
  if (!bday.ok) return bday

  const lastContactDate = draft.lastContactDate.trim()
  if (lastContactDate && !parseDateParts(lastContactDate)) {
    return { ok: false, error: 'last contact date must be a valid YYYY-MM-DD calendar date.' }
  }

  const cadenceRaw = draft.contactIntervalDays.trim()
  let cadence: number | null = null
  if (cadenceRaw) {
    cadence = parseStrictInt(cadenceRaw)
    if (cadence === null || cadence < MIN_CONTACT_INTERVAL_DAYS || cadence > MAX_CONTACT_INTERVAL_DAYS) {
      return { ok: false, error: `contact cadence must be between ${MIN_CONTACT_INTERVAL_DAYS} and ${MAX_CONTACT_INTERVAL_DAYS} days.` }
    }
  }

  return {
    ok: true,
    value: {
      display_name: displayName,
      aliases: parsedAliases.aliases,
      birthday_month: bday.month,
      birthday_day: bday.day,
      birthday_year: bday.year,
      last_contact_date: lastContactDate,
      contact_interval_days: cadence,
    },
  }
}

export function buildPersonCreateInput(draft: PersonDraft): { ok: true; input: PersonCreateInput } | { ok: false; error: string } {
  const checked = validatePersonFields(draft)
  if (!checked.ok) return checked
  const v = checked.value
  const input: PersonCreateInput = { display_name: v.display_name }
  if (v.aliases.length > 0) input.aliases = v.aliases
  if (v.birthday_month !== null && v.birthday_day !== null) {
    input.birthday_month = v.birthday_month
    input.birthday_day = v.birthday_day
    if (v.birthday_year !== null) input.birthday_year = v.birthday_year
  }
  if (v.last_contact_date) input.last_contact_date = v.last_contact_date
  if (v.contact_interval_days !== null) input.contact_interval_days = v.contact_interval_days
  return { ok: true, input }
}

const sameStrings = (a: readonly string[], b: readonly string[]) =>
  a.length === b.length && a.every((item, idx) => item === b[idx])

// Diff against `current` so untouched fields (especially `last_contact_date`) are omitted and
// `last_contact_source` (e.g. `imessage`) is preserved when editing unrelated fields.
export function buildPersonUpdatePatch(
  draft: PersonDraft,
  current: PersonRecord,
): { ok: true; patch: PersonUpdatePatch; changedFields: string[] } | { ok: false; error: string } {
  const checked = validatePersonFields(draft)
  if (!checked.ok) return checked
  const v = checked.value
  const patch: PersonUpdatePatch = {}
  const changed: string[] = []

  if (v.display_name !== current.display_name) {
    patch.display_name = v.display_name
    changed.push('name')
  }
  if (!sameStrings(v.aliases, current.aliases)) {
    patch.aliases = v.aliases
    changed.push('aliases')
  }
  const bdayMonthChanged = v.birthday_month !== current.birthday_month
  const bdayDayChanged = v.birthday_day !== current.birthday_day
  const bdayYearChanged = v.birthday_year !== current.birthday_year
  if (bdayMonthChanged || bdayDayChanged || bdayYearChanged) {
    if (bdayMonthChanged || bdayDayChanged) {
      patch.birthday_month = v.birthday_month
      patch.birthday_day = v.birthday_day
      patch.birthday_year = v.birthday_year
    } else {
      patch.birthday_year = v.birthday_year
    }
    changed.push('birthday')
  }
  const currentContactDate = current.last_contact_date ?? ''
  if (v.last_contact_date !== currentContactDate) {
    patch.last_contact_date = v.last_contact_date || null
    changed.push('last contact')
  }
  if (v.contact_interval_days !== current.contact_interval_days) {
    patch.contact_interval_days = v.contact_interval_days
    changed.push('cadence')
  }
  if (!changed.length) return { ok: false, error: 'no fields changed.' }
  return { ok: true, patch, changedFields: changed }
}

export function describePersonChanges(before: PersonRecord, after: PersonRecord, hostToday?: string): string[] {
  const changes: string[] = []
  if (before.display_name !== after.display_name) {
    changes.push(`name: “${after.display_name}”`)
  }
  if (!sameStrings(before.aliases, after.aliases)) {
    changes.push(`aliases: ${after.aliases.length ? after.aliases.join(', ') : 'none'}`)
  }
  if (
    before.birthday_month !== after.birthday_month
    || before.birthday_day !== after.birthday_day
    || before.birthday_year !== after.birthday_year
  ) {
    const label = formatBirthday(after.birthday_month, after.birthday_day, after.birthday_year)
    changes.push(`birthday: ${label || 'cleared'}`)
  }
  if (before.last_contact_at !== after.last_contact_at || before.last_contact_source !== after.last_contact_source) {
    changes.push(
      after.last_contact_date
        ? `last contact: ${formatCalendarDate(after.last_contact_date, hostToday)}${after.last_contact_source ? ` (${sourceChannelLabel(after.last_contact_source)})` : ''}`
        : 'last contact: cleared',
    )
  }
  if (before.contact_interval_days !== after.contact_interval_days) {
    changes.push(
      after.contact_interval_days !== null
        ? `cadence: every ${after.contact_interval_days} days`
        : 'cadence: off',
    )
  }
  return changes
}

export function describePersonSnapshot(person: PersonRecord, hostToday?: string): string {
  const parts = [`v${person.version}`, `name “${person.display_name}”`]
  if (person.aliases.length) parts.push(`aliases: ${person.aliases.join(', ')}`)
  const bday = formatBirthday(person.birthday_month, person.birthday_day, person.birthday_year)
  if (bday) parts.push(`birthday ${bday}`)
  if (person.last_contact_date) {
    const src = person.last_contact_source ? ` (${sourceChannelLabel(person.last_contact_source)})` : ''
    parts.push(`last contact ${formatCalendarDate(person.last_contact_date, hostToday)}${src}`)
  }
  if (person.contact_interval_days !== null) parts.push(`cadence every ${person.contact_interval_days}d`)
  return parts.join(' · ')
}

// ---- Commitment draft, validation, diffing, snooze, and change descriptions --------------------------------------
export type CommitmentDraft = {
  direction: CommitmentDirection
  summary: string
  dueDate: string
  dueTime: string
  reviewOn: string
  cancel: boolean
}

export function commitmentToDraft(commitment?: CommitmentRecord): CommitmentDraft {
  return {
    direction: commitment?.direction ?? 'operator_to_person',
    summary: commitment?.summary ?? '',
    dueDate: commitment?.due_date ?? '',
    dueTime: commitment?.due_time ?? '',
    reviewOn: commitment?.review_on ?? '',
    cancel: commitment?.status === 'canceled',
  }
}

type ValidatedCommitmentFields = {
  direction: CommitmentDirection
  summary: string
  dueDate: string
  dueTime: string
  reviewOn: string | null
  cancel: boolean
}

function validateCommitmentFields(draft: CommitmentDraft): { ok: true; value: ValidatedCommitmentFields } | { ok: false; error: string } {
  if (hasForbiddenControl(draft.summary)) {
    return { ok: false, error: 'summary contains unsupported control or invisible characters.' }
  }
  const summary = draft.summary.trim()
  if (!summary) return { ok: false, error: 'commitment summary is required.' }
  if (summary.length > MAX_SUMMARY_CHARS || utf8Bytes(summary) > MAX_SUMMARY_BYTES) {
    return { ok: false, error: `summary must be at most ${MAX_SUMMARY_CHARS} characters (${MAX_SUMMARY_BYTES} UTF-8 bytes).` }
  }

  const dueDate = draft.dueDate.trim()
  const dueTime = draft.dueTime.trim()
  if (dueTime && !dueDate) {
    return { ok: false, error: 'enter a due date before setting a due time.' }
  }
  if (dueDate && !parseDateParts(dueDate)) {
    return { ok: false, error: 'due date must be a valid YYYY-MM-DD calendar date (and optional HH:MM time).' }
  }
  if (dueTime && !parseTimeParts(dueTime)) {
    return { ok: false, error: 'due time must be a valid HH:MM time.' }
  }

  const reviewRaw = draft.reviewOn.trim()
  let reviewOn: string | null = null
  if (reviewRaw) {
    if (!parseDateParts(reviewRaw)) return { ok: false, error: 'review date must be a valid YYYY-MM-DD calendar date.' }
    reviewOn = reviewRaw
  }

  return {
    ok: true,
    value: {
      direction: draft.direction,
      summary,
      dueDate,
      dueTime,
      reviewOn,
      cancel: draft.cancel,
    },
  }
}

export function buildCommitmentCreateInput(
  personId: string,
  draft: CommitmentDraft,
): { ok: true; input: CommitmentCreateInput } | { ok: false; error: string } {
  const checked = validateCommitmentFields(draft)
  if (!checked.ok) return checked
  const v = checked.value
  const input: CommitmentCreateInput = {
    person_id: personId,
    direction: v.direction,
    summary: v.summary,
  }
  if (v.dueDate) {
    input.due_date = v.dueDate
    if (v.dueTime) input.due_time = v.dueTime
  }
  if (v.reviewOn !== null) input.review_on = v.reviewOn
  return { ok: true, input }
}

function applyDueChange(
  v: ValidatedCommitmentFields,
  current: CommitmentRecord,
  patch: CommitmentUpdatePatch,
  changed: string[],
): boolean {
  const currentDueDate = current.due_date ?? ''
  const currentDueTime = current.due_time ?? ''
  const dueChanged = v.dueDate !== currentDueDate || (v.dueDate !== '' && (v.dueTime || '12:00') !== currentDueTime)
  if (!dueChanged) return current.due_date !== null
  if (v.dueDate) {
    patch.due_date = v.dueDate
    if (v.dueTime) patch.due_time = v.dueTime
  } else {
    patch.due_date = null
  }
  changed.push('due date')
  return v.dueDate !== ''
}

export function buildCommitmentUpdatePatch(
  draft: CommitmentDraft,
  current: CommitmentRecord,
): { ok: true; patch: CommitmentUpdatePatch; changedFields: string[] } | { ok: false; error: string } {
  const checked = validateCommitmentFields(draft)
  if (!checked.ok) return checked
  const v = checked.value
  const patch: CommitmentUpdatePatch = {}
  const changed: string[] = []

  if (v.summary !== current.summary) {
    patch.summary = v.summary
    changed.push('summary')
  }
  if (v.direction !== current.direction) {
    patch.direction = v.direction
    changed.push('direction')
  }

  const effectiveHasDue = applyDueChange(v, current, patch, changed)
  if (v.reviewOn !== (current.review_on ?? null)) {
    if (v.reviewOn === null && !effectiveHasDue && !v.cancel) {
      return { ok: false, error: 'an active undated commitment needs a review date or a due date.' }
    }
    patch.review_on = v.reviewOn
    changed.push('review date')
  }

  if (v.cancel && current.status !== 'canceled') {
    patch.status = 'canceled'
    changed.push('status')
  }

  if (!changed.length) return { ok: false, error: 'no fields changed.' }
  return { ok: true, patch, changedFields: changed }
}

export function validateSnoozeDays(raw: string): { ok: true; days: number } | { ok: false; error: string } {
  const days = parseStrictInt(raw)
  if (days === null || days < MIN_SNOOZE_DAYS || days > MAX_SNOOZE_DAYS) {
    return { ok: false, error: `snooze days must be a whole number from ${MIN_SNOOZE_DAYS} to ${MAX_SNOOZE_DAYS}.` }
  }
  return { ok: true, days }
}

export function describeCommitmentChanges(before: CommitmentRecord, after: CommitmentRecord, hostToday?: string): string[] {
  const changes: string[] = []
  if (before.summary !== after.summary) changes.push('summary updated')
  if (before.direction !== after.direction) changes.push(`direction: ${directionLabel(after.direction)}`)
  if (before.due_at !== after.due_at) {
    changes.push(after.due_date ? `due: ${formatCalendarDate(after.due_date, hostToday)}` : 'due date cleared')
  }
  if (before.review_on !== after.review_on) {
    changes.push(after.review_on ? `review: ${formatCalendarDate(after.review_on, hostToday)}` : 'review date cleared')
  }
  if (before.status !== after.status) changes.push(`status: ${after.status}`)
  return changes
}

export function describeCommitmentSnapshot(commitment: CommitmentRecord, hostToday?: string): string {
  const parts = [`v${commitment.version}`, commitment.status, directionShortLabel(commitment.direction)]
  if (commitment.due_date) parts.push(`due ${formatCalendarDate(commitment.due_date, hostToday)}`)
  if (commitment.review_on) parts.push(`review ${formatCalendarDate(commitment.review_on, hostToday)}`)
  const shortSummary = commitment.summary.length > 80 ? `${commitment.summary.slice(0, 80)}…` : commitment.summary
  parts.push(`“${shortSummary}”`)
  return parts.join(' · ')
}

export type PersonalErrorInfo = {
  text: string
  conflict: boolean
  notFound: boolean
  invalidState: boolean
  unknown: boolean
  retryable: boolean
}

// Safe user-facing refusal mapping. Server details are already content-free; normalize casing cleanly.
export function personalErrorText(error: unknown, fallback: string): PersonalErrorInfo {
  if (error instanceof UnknownWrite) {
    return {
      text: error.message,
      conflict: false,
      notFound: false,
      invalidState: false,
      unknown: true,
      retryable: false,
    }
  }
  if (error instanceof MainRefusal && error.code) {
    const code = error.code
    const detail = error.message ? error.message.charAt(0).toLowerCase() + error.message.slice(1) : fallback
    if (code === 'conflict') {
      return {
        text: 'this record changed since you opened it. current data has been reloaded.',
        conflict: true,
        notFound: false,
        invalidState: false,
        unknown: false,
        retryable: false,
      }
    }
    if (code === 'not_found' || code === 'create_id_consumed') {
      return {
        text: 'this record was not found. it may have been deleted.',
        conflict: false,
        notFound: true,
        invalidState: false,
        unknown: false,
        retryable: false,
      }
    }
    if (code === 'invalid_state') {
      return {
        text: detail,
        conflict: false,
        notFound: false,
        invalidState: true,
        unknown: false,
        retryable: false,
      }
    }
    if (code === 'database_busy') {
      return {
        text: 'the local store is busy right now. wait a moment and retry.',
        conflict: false,
        notFound: false,
        invalidState: false,
        unknown: false,
        retryable: true,
      }
    }
    return {
      text: detail,
      conflict: false,
      notFound: false,
      invalidState: false,
      unknown: false,
      retryable: error.retryable,
    }
  }
  return {
    text: fallback,
    conflict: false,
    notFound: false,
    invalidState: false,
    unknown: false,
    retryable: true,
  }
}
