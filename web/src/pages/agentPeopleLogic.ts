// Pure validation, patch diffing, date/reminder helpers, URL builders, and CAS conflict formatting
// for structured people and commitments in /agent?memory&view=people (NM-267 S4).
import {
  type CommitmentCreateInput,
  type CommitmentDirection,
  type CommitmentRecord,
  type CommitmentUpdatePatch,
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

export function localTodayIso(now = new Date()): string {
  return `${now.getFullYear()}-${pad2(now.getMonth() + 1)}-${pad2(now.getDate())}`
}

export function isoTimestampToLocalDate(iso: string | null): string {
  if (!iso) return ''
  const parsed = new Date(iso)
  if (Number.isNaN(parsed.getTime())) return ''
  return `${parsed.getFullYear()}-${pad2(parsed.getMonth() + 1)}-${pad2(parsed.getDate())}`
}

export function isoTimestampToLocalTime(iso: string | null): string {
  if (!iso) return ''
  const parsed = new Date(iso)
  if (Number.isNaN(parsed.getTime())) return ''
  return `${pad2(parsed.getHours())}:${pad2(parsed.getMinutes())}`
}

// Convert a local calendar date (and optional local HH:MM, defaulting to 12:00 noon so local-date
// conversion in personal_manager never shifts across midnight) into a UTC ISO-8601 timestamp.
export function localDateTimeToIso(dateStr: string, timeStr = '12:00'): string | null {
  const parts = parseDateParts(dateStr)
  if (!parts) return null
  const trimmedTime = timeStr.trim() || '12:00'
  const tMatch = TIME_RE.exec(trimmedTime)
  if (!tMatch) return null
  const hour = Number(tMatch[1])
  const minute = Number(tMatch[2])
  if (hour > 23 || minute > 59) return null
  const dt = new Date(parts.year, parts.month - 1, parts.day, hour, minute, 0, 0)
  if (Number.isNaN(dt.getTime())) return null
  const utcYear = dt.getUTCFullYear()
  if (utcYear < MIN_BIRTHDAY_YEAR || utcYear > MAX_BIRTHDAY_YEAR) return null
  return dt.toISOString()
}

function dayNumber(year: number, month: number, day: number): number {
  return Math.floor(Date.UTC(year, month - 1, day) / 86_400_000)
}

function localDayNumber(now = new Date()): number {
  return dayNumber(now.getFullYear(), now.getMonth() + 1, now.getDate())
}

export function formatCalendarDate(ymd: string, now = new Date()): string {
  const parts = parseDateParts(ymd)
  if (!parts) return ymd
  const base = `${MONTH_SHORT[parts.month - 1]} ${parts.day}`
  return parts.year === now.getFullYear() ? base : `${base}, ${parts.year}`
}

export function formatTimestampDate(iso: string, now = new Date()): string {
  const ymd = isoTimestampToLocalDate(iso)
  return ymd ? formatCalendarDate(ymd, now) : iso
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

export function daysUntilBirthday(month: number, day: number, now = new Date()): number {
  const todayNum = localDayNumber(now)
  const year = now.getFullYear()
  let occ = birthdayOccurrenceDay(month, day, year)
  let occNum = dayNumber(occ.year, occ.month, occ.day)
  if (occNum < todayNum) {
    occ = birthdayOccurrenceDay(month, day, year + 1)
    occNum = dayNumber(occ.year, occ.month, occ.day)
  }
  return occNum - todayNum
}

export function birthdayUpcomingLabel(month: number | null, day: number | null, now = new Date()): string | null {
  if (month === null || day === null) return null
  const days = daysUntilBirthday(month, day, now)
  if (days === 0) return 'birthday today'
  if (days === 1) return 'birthday tomorrow'
  if (days <= 14) return `birthday in ${days}d`
  return null
}

export type CadenceStatus = {
  state: 'none' | 'waiting' | 'ok' | 'soon' | 'lapsed'
  label: string
  detail: string
  urgent: boolean
}

export function cadenceStatus(
  lastContactAt: string | null,
  intervalDays: number | null,
  now = new Date(),
): CadenceStatus {
  if (intervalDays === null) {
    return { state: 'none', label: 'off (opt-in)', detail: 'opt-in contact reminders are off', urgent: false }
  }
  if (!lastContactAt) {
    return {
      state: 'waiting',
      label: `every ${intervalDays}d`,
      detail: `every ${intervalDays} days · reminders start after first recorded contact`,
      urgent: false,
    }
  }
  const ymd = isoTimestampToLocalDate(lastContactAt)
  const parts = parseDateParts(ymd)
  if (!parts) {
    return { state: 'ok', label: `every ${intervalDays}d`, detail: `every ${intervalDays} days`, urgent: false }
  }
  const lapseNum = dayNumber(parts.year, parts.month, parts.day) + intervalDays
  const diff = lapseNum - localDayNumber(now)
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
  commitment: Pick<CommitmentRecord, 'due_at' | 'review_on' | 'status'>,
  now = new Date(),
): CommitmentScheduleInfo {
  if (commitment.status === 'completed') return { tone: 'good', label: 'completed', urgent: false }
  if (commitment.status === 'canceled') return { tone: 'neutral', label: 'canceled', urgent: false }
  const todayNum = localDayNumber(now)
  if (commitment.due_at) {
    const ymd = isoTimestampToLocalDate(commitment.due_at)
    const parts = parseDateParts(ymd)
    const short = parts ? formatCalendarDate(ymd, now) : commitment.due_at
    const secondary = commitment.review_on ? `review ${formatCalendarDate(commitment.review_on, now)}` : undefined
    if (!parts) return { tone: 'neutral', label: `due ${short}`, secondary, urgent: false }
    const diff = dayNumber(parts.year, parts.month, parts.day) - todayNum
    if (diff < 0) return { tone: 'bad', label: `overdue ${-diff}d · ${short}`, secondary, urgent: true }
    if (diff === 0) return { tone: 'warn', label: `due today · ${short}`, secondary, urgent: true }
    if (diff <= 7) return { tone: 'warn', label: `due in ${diff}d · ${short}`, secondary, urgent: true }
    return { tone: 'neutral', label: `due ${short}`, secondary, urgent: false }
  }
  if (commitment.review_on) {
    const parts = parseDateParts(commitment.review_on)
    const short = formatCalendarDate(commitment.review_on, now)
    if (!parts) return { tone: 'neutral', label: `review ${short}`, urgent: false }
    const diff = dayNumber(parts.year, parts.month, parts.day) - todayNum
    if (diff < 0) return { tone: 'warn', label: `review overdue ${-diff}d · ${short}`, urgent: true }
    if (diff === 0) return { tone: 'warn', label: `review today · ${short}`, urgent: true }
    if (diff === 1) return { tone: 'neutral', label: `review tomorrow · ${short}`, urgent: true }
    if (diff <= 7) return { tone: 'neutral', label: `review in ${diff}d · ${short}`, urgent: false }
    return { tone: 'neutral', label: `review ${short}`, urgent: false }
  }
  return { tone: 'neutral', label: 'no date', urgent: false }
}

export function snoozeTargetDate(days: number, now = new Date()): string {
  const target = new Date(now.getFullYear(), now.getMonth(), now.getDate() + days)
  return `${target.getFullYear()}-${pad2(target.getMonth() + 1)}-${pad2(target.getDate())}`
}

export type DueSoonPersonAlert = {
  kind: 'birthday' | 'cadence'
  person: PersonRecord
  tone: 'neutral' | 'warn' | 'bad'
  label: string
  daysSort: number
}

export function collectDueSoonPeople(people: readonly PersonRecord[], now = new Date()): DueSoonPersonAlert[] {
  const alerts: DueSoonPersonAlert[] = []
  for (const person of people) {
    if (person.birthday_month !== null && person.birthday_day !== null) {
      const bdayLabel = birthdayUpcomingLabel(person.birthday_month, person.birthday_day, now)
      if (bdayLabel) {
        const days = daysUntilBirthday(person.birthday_month, person.birthday_day, now)
        alerts.push({
          kind: 'birthday',
          person,
          tone: days <= 2 ? 'warn' : 'neutral',
          label: `${bdayLabel} · ${formatBirthday(person.birthday_month, person.birthday_day, null)}`,
          daysSort: days,
        })
      }
    }
    const cadence = cadenceStatus(person.last_contact_at, person.contact_interval_days, now)
    if (cadence.urgent) {
      const ymd = isoTimestampToLocalDate(person.last_contact_at)
      const parts = parseDateParts(ymd)
      const daysSort = parts && person.contact_interval_days !== null
        ? dayNumber(parts.year, parts.month, parts.day) + person.contact_interval_days - localDayNumber(now)
        : 0
      alerts.push({
        kind: 'cadence',
        person,
        tone: cadence.state === 'lapsed' ? 'warn' : 'neutral',
        label: cadence.label,
        daysSort,
      })
    }
  }
  alerts.sort((a, b) => a.daysSort - b.daysSort || a.person.display_name.localeCompare(b.person.display_name))
  return alerts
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
    lastContactDate: isoTimestampToLocalDate(person?.last_contact_at ?? null),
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
  last_contact_at: string | null
  contact_interval_days: number | null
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

  const monthRaw = draft.birthdayMonth.trim()
  const dayRaw = draft.birthdayDay.trim()
  const yearRaw = draft.birthdayYear.trim()
  let month: number | null = null
  let day: number | null = null
  let year: number | null = null
  if (monthRaw || dayRaw || yearRaw) {
    if (!monthRaw || !dayRaw) {
      return { ok: false, error: 'birthday month and day must be set together.' }
    }
    month = parseStrictInt(monthRaw)
    day = parseStrictInt(dayRaw)
    if (month === null || month < 1 || month > 12) return { ok: false, error: 'birthday month must be between 1 and 12.' }
    if (day === null || day < 1 || day > 31) return { ok: false, error: 'birthday day must be between 1 and 31.' }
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
  }

  const lastContactDate = draft.lastContactDate.trim()
  let lastContactAt: string | null = null
  if (lastContactDate) {
    lastContactAt = localDateTimeToIso(lastContactDate, '12:00')
    if (!lastContactAt) return { ok: false, error: 'last contact date must be a valid YYYY-MM-DD calendar date.' }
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
      birthday_month: month,
      birthday_day: day,
      birthday_year: year,
      last_contact_date: lastContactDate,
      last_contact_at: lastContactAt,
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
  if (v.last_contact_at !== null) input.last_contact_at = v.last_contact_at
  if (v.contact_interval_days !== null) input.contact_interval_days = v.contact_interval_days
  return { ok: true, input }
}

const sameStrings = (a: readonly string[], b: readonly string[]) =>
  a.length === b.length && a.every((item, idx) => item === b[idx])

// Diff against `current` so untouched fields (especially `last_contact_at`) are omitted and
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
  const currentContactDate = isoTimestampToLocalDate(current.last_contact_at)
  if (v.last_contact_date !== currentContactDate) {
    patch.last_contact_at = v.last_contact_at
    changed.push('last contact')
  }
  if (v.contact_interval_days !== current.contact_interval_days) {
    patch.contact_interval_days = v.contact_interval_days
    changed.push('cadence')
  }
  if (!changed.length) return { ok: false, error: 'no fields changed.' }
  return { ok: true, patch, changedFields: changed }
}

export function describePersonChanges(before: PersonRecord, after: PersonRecord, now = new Date()): string[] {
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
      after.last_contact_at
        ? `last contact: ${formatTimestampDate(after.last_contact_at, now)}${after.last_contact_source ? ` (${sourceChannelLabel(after.last_contact_source)})` : ''}`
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

export function describePersonSnapshot(person: PersonRecord, now = new Date()): string {
  const parts = [`v${person.version}`, `name “${person.display_name}”`]
  if (person.aliases.length) parts.push(`aliases: ${person.aliases.join(', ')}`)
  const bday = formatBirthday(person.birthday_month, person.birthday_day, person.birthday_year)
  if (bday) parts.push(`birthday ${bday}`)
  if (person.last_contact_at) {
    const src = person.last_contact_source ? ` (${sourceChannelLabel(person.last_contact_source)})` : ''
    parts.push(`last contact ${formatTimestampDate(person.last_contact_at, now)}${src}`)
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
    dueDate: isoTimestampToLocalDate(commitment?.due_at ?? null),
    dueTime: commitment?.due_at ? isoTimestampToLocalTime(commitment.due_at) : '',
    reviewOn: commitment?.review_on ?? '',
    cancel: commitment?.status === 'canceled',
  }
}

type ValidatedCommitmentFields = {
  direction: CommitmentDirection
  summary: string
  dueDate: string
  dueTime: string
  dueAt: string | null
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
  let dueAt: string | null = null
  if (dueDate) {
    dueAt = localDateTimeToIso(dueDate, dueTime || '12:00')
    if (!dueAt) return { ok: false, error: 'due date must be a valid YYYY-MM-DD calendar date (and optional HH:MM time).' }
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
      dueAt,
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
  if (v.dueAt !== null) input.due_at = v.dueAt
  if (v.reviewOn !== null) input.review_on = v.reviewOn
  return { ok: true, input }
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

  const currentDueDate = isoTimestampToLocalDate(current.due_at)
  const currentDueTime = current.due_at ? isoTimestampToLocalTime(current.due_at) : ''
  const dueChanged = v.dueDate !== currentDueDate || (v.dueDate !== '' && (v.dueTime || '12:00') !== currentDueTime)
  if (dueChanged) {
    patch.due_at = v.dueAt
    changed.push('due date')
  }

  const effectiveDue = dueChanged ? v.dueAt : current.due_at
  const currentReview = current.review_on ?? null
  if (v.reviewOn !== currentReview) {
    if (v.reviewOn === null && effectiveDue === null && !v.cancel) {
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

export function describeCommitmentChanges(before: CommitmentRecord, after: CommitmentRecord, now = new Date()): string[] {
  const changes: string[] = []
  if (before.summary !== after.summary) changes.push('summary updated')
  if (before.direction !== after.direction) changes.push(`direction: ${directionLabel(after.direction)}`)
  if (before.due_at !== after.due_at) {
    changes.push(after.due_at ? `due: ${formatTimestampDate(after.due_at, now)}` : 'due date cleared')
  }
  if (before.review_on !== after.review_on) {
    changes.push(after.review_on ? `review: ${formatCalendarDate(after.review_on, now)}` : 'review date cleared')
  }
  if (before.status !== after.status) changes.push(`status: ${after.status}`)
  return changes
}

export function describeCommitmentSnapshot(commitment: CommitmentRecord, now = new Date()): string {
  const parts = [`v${commitment.version}`, commitment.status, directionShortLabel(commitment.direction)]
  if (commitment.due_at) parts.push(`due ${formatTimestampDate(commitment.due_at, now)}`)
  if (commitment.review_on) parts.push(`review ${formatCalendarDate(commitment.review_on, now)}`)
  const shortSummary = commitment.summary.length > 80 ? `${commitment.summary.slice(0, 80)}…` : commitment.summary
  parts.push(`“${shortSummary}”`)
  return parts.join(' · ')
}

export type PersonalErrorInfo = {
  text: string
  conflict: boolean
  notFound: boolean
  invalidState: boolean
  retryable: boolean
}

// Safe user-facing refusal mapping. Server details are already content-free; normalize casing cleanly.
export function personalErrorText(error: unknown, fallback: string): PersonalErrorInfo {
  if (error instanceof MainRefusal && error.code) {
    const code = error.code
    const detail = error.message ? error.message.charAt(0).toLowerCase() + error.message.slice(1) : fallback
    if (code === 'conflict') {
      return {
        text: 'this record changed since you opened it. current data has been reloaded.',
        conflict: true,
        notFound: false,
        invalidState: false,
        retryable: false,
      }
    }
    if (code === 'not_found') {
      return {
        text: 'this record was not found. it may have been deleted.',
        conflict: false,
        notFound: true,
        invalidState: false,
        retryable: false,
      }
    }
    if (code === 'invalid_state') {
      return {
        text: detail,
        conflict: false,
        notFound: false,
        invalidState: true,
        retryable: false,
      }
    }
    if (code === 'database_busy') {
      return {
        text: 'the local store is busy right now. wait a moment and retry.',
        conflict: false,
        notFound: false,
        invalidState: false,
        retryable: true,
      }
    }
    return {
      text: detail,
      conflict: false,
      notFound: false,
      invalidState: false,
      retryable: error.retryable,
    }
  }
  return {
    text: fallback,
    conflict: false,
    notFound: false,
    invalidState: false,
    retryable: true,
  }
}
