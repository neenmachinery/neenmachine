// Inline forms (create/edit person, create/edit commitment, snooze) with CAS conflict recovery,
// UnknownWrite create reconciliation, host-calendar date commands, and retention delete dialog (NM-267 S4).
import { type KeyboardEvent, type ReactNode, type RefObject, useEffect, useId, useRef, useState } from 'react'
import { Dialog } from '../Dialog'
import { holdFocusForWrite } from '../formWrite'
import { Button, Checkbox, composing, focusLanding, Input, NameField, Segmented } from '../ui'
import {
  type CommitmentDeleteResult,
  type CommitmentDirection,
  type CommitmentRecord,
  createCommitment,
  createPerson,
  deleteCommitment,
  deletePerson,
  type PersonDeleteResult,
  type PersonRecord,
  readCommitment,
  readCommitments,
  readPeople,
  readPerson,
  updateCommitment,
  updatePerson,
} from './agentMainApi'
import {
  buildCommitmentCreateInput,
  buildCommitmentUpdatePatch,
  buildPersonCreateInput,
  buildPersonUpdatePatch,
  type CommitmentDraft,
  commitmentToDraft,
  describeCommitmentChanges,
  describeCommitmentSnapshot,
  describePersonChanges,
  describePersonSnapshot,
  formatCalendarDate,
  MAX_BIRTHDAY_YEAR,
  MAX_CONTACT_INTERVAL_DAYS,
  MAX_DISPLAY_NAME_CHARS,
  MAX_SNOOZE_DAYS,
  MAX_SUMMARY_BYTES,
  MAX_SUMMARY_CHARS,
  MIN_BIRTHDAY_YEAR,
  MIN_CONTACT_INTERVAL_DAYS,
  MIN_SNOOZE_DAYS,
  MONTH_LONG,
  type PersonDraft,
  personalErrorText,
  personToDraft,
  RETAINED_STORES_SUMMARY,
  snoozeTargetDate,
  sourceChannelLabel,
  utf8Bytes,
  validateSnoozeDays,
} from './agentPeopleLogic'

export const peopleActionStyle = 'scroll-mt-[60px] max-[700px]:scroll-mt-[68px] pointer-coarse:scroll-mt-[68px] max-[700px]:min-h-target-coarse max-[700px]:min-w-target-coarse'
const fieldLabelStyle = 'font-mono text-2xs font-medium text-muted'
const inputBoxStyle = 'w-full min-w-0 border! border-line-control bg-canvas!'
const selectBoxStyle = 'box-border h-target-pointer min-h-target-pointer w-full min-w-0 border border-line-control bg-canvas px-2 font-mono text-base text-fg outline-none focus-visible:border-fg focus-visible:focus-indicator max-[700px]:h-target-coarse max-[700px]:min-h-target-coarse max-[700px]:text-input-touch pointer-coarse:h-target-coarse pointer-coarse:min-h-target-coarse pointer-coarse:text-input-touch'
const textareaBoxStyle = 'box-border block w-full min-w-0 resize-y border border-line-control bg-canvas px-2.5 py-2 font-mono text-base/[22px] text-fg outline-none placeholder:text-muted focus-visible:border-fg focus-visible:focus-indicator max-[700px]:text-input-touch pointer-coarse:text-input-touch'

const RECONCILE_LIMIT = 100
const RECONCILE_MAX_PAGES = 55

const directionOptions: { value: CommitmentDirection; label: string }[] = [
  { value: 'operator_to_person', label: 'i promised them' },
  { value: 'person_to_operator', label: 'they promised me' },
]

function cancelOnEscape(event: KeyboardEvent, busy: boolean, onCancel: () => void) {
  if (event.key !== 'Escape' || composing(event) || event.defaultPrevented || busy) return
  event.preventDefault()
  event.stopPropagation()
  onCancel()
}

function Field({ label, hint, children }: {
  label: string
  hint?: string
  children: (id: string, hintId?: string) => ReactNode
}) {
  const id = useId()
  const hintId = hint ? `${id}-hint` : undefined
  return <div className="grid min-w-0 gap-1">
    <label htmlFor={id} className={fieldLabelStyle}>{label}</label>
    {children(id, hintId)}
    {hint && <p id={hintId} className="m-0 font-mono text-2xs text-muted wrap-anywhere">{hint}</p>}
  </div>
}

async function readAllMatchingPeople(displayName: string, signal: AbortSignal): Promise<{ matches: PersonRecord[]; today: string }> {
  const needle = displayName.trim().toLocaleLowerCase()
  const matches: PersonRecord[] = []
  let offset = 0
  let today = ''
  for (let pageIndex = 0; pageIndex < RECONCILE_MAX_PAGES; pageIndex++) {
    const page = await readPeople({ q: displayName, limit: RECONCILE_LIMIT, offset }, signal)
    today = page.today
    for (const row of page.people) {
      if (row.display_name.trim().toLocaleLowerCase() === needle) matches.push(row)
    }
    if (page.next_offset === null) break
    offset = page.next_offset
  }
  return { matches, today }
}

async function readAllMatchingCommitments(
  personId: string,
  summary: string,
  direction: CommitmentDirection,
  signal: AbortSignal,
): Promise<{ matches: CommitmentRecord[]; today: string }> {
  const needle = summary.trim().toLocaleLowerCase()
  const matches: CommitmentRecord[] = []
  let offset = 0
  let today = ''
  for (let pageIndex = 0; pageIndex < RECONCILE_MAX_PAGES; pageIndex++) {
    const page = await readCommitments({ person_id: personId, status: 'all', limit: RECONCILE_LIMIT, offset }, signal)
    today = page.today
    for (const row of page.commitments) {
      if (row.direction === direction && row.summary.trim().toLocaleLowerCase() === needle) matches.push(row)
    }
    if (page.next_offset === null) break
    offset = page.next_offset
  }
  return { matches, today }
}

type UnknownCreateState<T> = {
  phase: 'checking' | 'refreshed' | 'refresh_failed'
  subject: string
  matches: T[]
  today?: string
  error?: string
}

function UnknownCreateBanner<T>({
  state,
  listLabel,
  singularNoun,
  pluralNoun,
  busy,
  alertRef,
  describe,
  onRetryRefresh,
  onConfirmChecked,
  extraActions,
}: {
  state: UnknownCreateState<T>
  listLabel: string
  singularNoun: string
  pluralNoun: string
  busy: boolean
  alertRef: RefObject<HTMLDivElement | null>
  describe: (item: T, today?: string) => string
  onRetryRefresh: () => void
  onConfirmChecked: () => void
  extraActions?: ReactNode
}) {
  if (state.phase === 'checking') {
    return <p role="status" className="m-0 border border-orange bg-canvas px-2.5 py-2 font-mono text-xs text-orange wrap-anywhere">
      could not confirm whether {state.subject} was created (it may have been saved). refreshing {listLabel} from the server — your draft is kept below…
    </p>
  }
  if (state.phase === 'refresh_failed') {
    return <div ref={alertRef} tabIndex={-1} role="alert"
      className="flex min-w-0 flex-wrap items-center justify-between gap-2 border border-danger bg-canvas px-2.5 py-2 font-mono text-xs text-danger outline-none focus:focus-indicator">
      <span className="min-w-0 flex-1 wrap-anywhere">
        could not confirm whether {state.subject} was created, and refreshing {listLabel} failed: {state.error} your draft is kept below — refresh to check before creating again.
      </span>
      <Button className={peopleActionStyle} disabled={busy} onClick={onRetryRefresh}>
        retry refresh
      </Button>
    </div>
  }
  const shown = state.matches.slice(0, 3)
  return <div ref={alertRef} tabIndex={-1} role="alert"
    className="grid min-w-0 gap-2 border border-orange bg-canvas px-2.5 py-2 font-mono text-xs text-orange outline-none focus:focus-indicator">
    <p className="m-0 wrap-anywhere">
      {state.matches.length > 0
        ? `could not confirm whether ${state.subject} was created. refreshed ${listLabel} from the server — found ${state.matches.length} matching ${state.matches.length === 1 ? singularNoun : pluralNoun} already saved (it may have succeeded). your draft is kept below.`
        : `could not confirm whether ${state.subject} was created. refreshed ${listLabel} from the server — no matching ${singularNoun} was found. your draft is kept below.`}
    </p>
    {shown.length > 0 && <ul className="m-0 grid list-none gap-1 p-0 text-muted">
      {shown.map((item, idx) => <li key={idx} className="wrap-anywhere">
        server record: {describe(item, state.today)}
      </li>)}
      {state.matches.length > shown.length && <li>…and {state.matches.length - shown.length} more</li>}
    </ul>}
    <div className="flex flex-wrap items-center gap-2">
      {extraActions}
      <Button className={peopleActionStyle} disabled={busy} onClick={onConfirmChecked}>
        i checked {listLabel} — allow new create
      </Button>
    </div>
  </div>
}

type RecordConflict = {
  phase: 'reloading' | 'stale' | 'locked' | 'gone'
  reason: 'conflict' | 'unknown'
  changes: string[]
  currentSnapshot: string
  matchesDraft: boolean
  reloadError?: string
}

function RecordConflictBanner({
  conflict,
  noun,
  version,
  lockedStatus,
  goneActionText,
  busy,
  alertRef,
  onUseCurrent,
  onRetryReload,
}: {
  conflict: RecordConflict | null
  noun: 'person' | 'commitment'
  version?: number
  lockedStatus?: string
  goneActionText: string
  busy: boolean
  alertRef: RefObject<HTMLDivElement | null>
  onUseCurrent?: () => void
  onRetryReload: () => void
}) {
  if (!conflict) return null
  if (conflict.phase === 'reloading') {
    return <p role="status" className="m-0 border border-orange bg-canvas px-2.5 py-2 font-mono text-xs text-orange wrap-anywhere">
      {conflict.reason === 'unknown'
        ? `could not confirm your update. reloading current ${noun} — your draft is kept below…`
        : `this ${noun} changed since you opened it. reloading current data — your draft is kept below…`}
    </p>
  }
  if (conflict.reloadError) {
    return <div ref={alertRef} tabIndex={-1} role="alert"
      className="flex min-w-0 flex-wrap items-center justify-between gap-2 border border-danger bg-canvas px-2.5 py-2 font-mono text-xs text-danger outline-none focus:focus-indicator">
      <span className="min-w-0 flex-1 wrap-anywhere">
        this {noun} changed, and reloading failed: {conflict.reloadError} your draft is kept below.
      </span>
      <Button className={peopleActionStyle} disabled={busy} onClick={onRetryReload}>retry reload</Button>
    </div>
  }
  if (conflict.phase === 'locked' && version !== undefined) {
    return <div ref={alertRef} tabIndex={-1} role="alert"
      className="grid min-w-0 gap-1 border border-orange bg-canvas px-2.5 py-2 font-mono text-xs text-orange outline-none focus:focus-indicator">
      <p className="m-0 wrap-anywhere">
        this {noun} is now {lockedStatus} (v{version}) and can no longer be edited. your draft is kept below for reference.
      </p>
      <p className="m-0 text-muted wrap-anywhere">current record: {conflict.currentSnapshot}</p>
    </div>
  }
  if (conflict.phase === 'gone') {
    return <div ref={alertRef} tabIndex={-1} role="alert"
      className="grid min-w-0 gap-1 border border-orange bg-canvas px-2.5 py-2 font-mono text-xs text-orange outline-none focus:focus-indicator">
      <p className="m-0 wrap-anywhere">
        this {noun} was deleted while you were editing. your draft is kept below — {goneActionText}.
      </p>
    </div>
  }
  if (version === undefined) return null
  const delta = conflict.changes.length > 0 ? `: ${conflict.changes.join('; ')}` : ''
  return <div ref={alertRef} tabIndex={-1} role="alert"
    className="grid min-w-0 gap-2 border border-orange bg-canvas px-2.5 py-2 font-mono text-xs text-orange outline-none focus:focus-indicator">
    <p className="m-0 wrap-anywhere">
      {conflict.reason === 'unknown'
        ? `could not confirm your update. reloaded current record (v${version}${delta}). your draft is kept below.`
        : `this ${noun} changed since you opened it (now v${version}${delta}). your draft is kept below.`}
    </p>
    <p className="m-0 text-muted wrap-anywhere">current record: {conflict.currentSnapshot}</p>
    {conflict.matchesDraft && <p className="m-0 text-fg wrap-anywhere">the reloaded record already matches your draft.</p>}
    {onUseCurrent && <div className="flex flex-wrap items-center gap-2">
      <Button className={peopleActionStyle} disabled={busy} onClick={onUseCurrent}>use current values</Button>
    </div>}
  </div>
}

function BirthdayFieldset({
  month,
  day,
  year,
  busy,
  onChange,
  onClear,
}: {
  month: string
  day: string
  year: string
  busy: boolean
  onChange: (field: 'birthdayMonth' | 'birthdayDay' | 'birthdayYear', value: string) => void
  onClear: () => void
}) {
  const monthId = useId()
  const dayId = useId()
  const yearId = useId()
  return <fieldset className="m-0 grid min-w-0 gap-1.5 border-0 p-0">
    <legend className={fieldLabelStyle}>birthday (month and day; year is optional and never inferred)</legend>
    <div className="grid min-w-0 grid-cols-1 gap-2 min-[520px]:grid-cols-[minmax(0,1.4fr)_minmax(0,0.8fr)_minmax(0,1fr)]">
      <div className="grid min-w-0 gap-1">
        <label htmlFor={monthId} className="font-mono text-2xs text-muted">month</label>
        <select id={monthId} className={selectBoxStyle} disabled={busy} value={month}
          onChange={(event) => onChange('birthdayMonth', event.target.value)}>
          <option value="">none</option>
          {MONTH_LONG.map((name, idx) => <option key={name} value={String(idx + 1)}>{`${idx + 1} · ${name}`}</option>)}
        </select>
      </div>
      <div className="grid min-w-0 gap-1">
        <label htmlFor={dayId} className="font-mono text-2xs text-muted">day</label>
        <Input id={dayId} type="number" inputMode="numeric" min={1} max={31} placeholder="1–31"
          className={inputBoxStyle} disabled={busy} value={day}
          onChange={(event) => onChange('birthdayDay', event.target.value)} />
      </div>
      <div className="grid min-w-0 gap-1">
        <label htmlFor={yearId} className="font-mono text-2xs text-muted">year (optional)</label>
        <Input id={yearId} type="number" inputMode="numeric" min={MIN_BIRTHDAY_YEAR} max={MAX_BIRTHDAY_YEAR} placeholder="optional"
          className={inputBoxStyle} disabled={busy} value={year}
          onChange={(event) => onChange('birthdayYear', event.target.value)} />
      </div>
    </div>
    {(month || day || year) && <div>
      <Button className={`ghost ${peopleActionStyle}`} disabled={busy} onClick={onClear}>
        clear birthday
      </Button>
    </div>}
  </fieldset>
}

export function PersonForm({
  mode,
  person,
  hostToday,
  onSaved,
  onReloaded,
  onUnknownWrite,
  onOpenExisting,
  onCancel,
}: {
  mode: 'create' | 'edit'
  person?: PersonRecord
  hostToday?: string
  onSaved: (saved: PersonRecord, created: boolean) => void
  onReloaded?: (fresh: PersonRecord) => void
  onUnknownWrite?: () => void
  onOpenExisting?: (existing: PersonRecord) => void
  onCancel: () => void
}) {
  const [draft, setDraft] = useState<PersonDraft>(() => personToDraft(person))
  const [basePerson, setBasePerson] = useState<PersonRecord | undefined>(person)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [conflict, setConflict] = useState<RecordConflict | null>(null)
  const [unknownCreate, setUnknownCreate] = useState<UnknownCreateState<PersonRecord> | null>(null)
  const submittedCreateNameRef = useRef('')

  const formRef = useRef<HTMLFormElement>(null)
  const nameRef = useRef<HTMLInputElement>(null)
  const alertRef = useRef<HTMLDivElement>(null)
  const reloadCtrlRef = useRef<AbortController | null>(null)
  const titleId = useId()

  useEffect(() => {
    formRef.current?.scrollIntoView({ block: 'nearest' })
    nameRef.current?.focus({ preventScroll: true })
    return () => reloadCtrlRef.current?.abort()
  }, [])

  useEffect(() => {
    if (conflict && conflict.phase !== 'reloading' && alertRef.current) {
      alertRef.current.scrollIntoView({ block: 'nearest' })
      focusLanding(alertRef.current)
    }
  }, [conflict?.phase, conflict?.currentSnapshot, conflict?.reloadError])

  useEffect(() => {
    if (unknownCreate && unknownCreate.phase !== 'checking' && alertRef.current) {
      alertRef.current.scrollIntoView({ block: 'nearest' })
      focusLanding(alertRef.current)
    }
  }, [unknownCreate?.phase, unknownCreate?.error, unknownCreate?.matches.length])

  const updateField = <K extends keyof PersonDraft>(field: K, value: PersonDraft[K]) => {
    setDraft((current) => ({ ...current, [field]: value }))
    setError('')
  }

  const reconcileCreatedPerson = async (displayName: string) => {
    reloadCtrlRef.current?.abort()
    const ctrl = new AbortController()
    reloadCtrlRef.current = ctrl
    const subject = `“${displayName}”`
    setUnknownCreate({ phase: 'checking', subject, matches: [] })
    try {
      const { matches, today } = await readAllMatchingPeople(displayName, ctrl.signal)
      if (ctrl.signal.aborted) return
      setUnknownCreate({ phase: 'refreshed', subject, matches, today })
    } catch (err) {
      if (ctrl.signal.aborted) return
      const info = personalErrorText(err, 'could not refresh people right now.')
      setUnknownCreate({ phase: 'refresh_failed', subject, matches: [], error: info.text })
    }
  }

  const reloadCurrentPerson = async (
    previous: PersonRecord,
    currentDraft: PersonDraft,
    reason: 'conflict' | 'unknown' = 'conflict',
  ) => {
    reloadCtrlRef.current?.abort()
    const ctrl = new AbortController()
    reloadCtrlRef.current = ctrl
    setConflict({ phase: 'reloading', reason, changes: [], currentSnapshot: '', matchesDraft: false })
    try {
      const fresh = await readPerson(previous.id, ctrl.signal)
      if (ctrl.signal.aborted) return
      const changes = describePersonChanges(previous, fresh, fresh.today)
      const patchCheck = buildPersonUpdatePatch(currentDraft, fresh)
      const matchesDraft = !patchCheck.ok && patchCheck.error === 'no fields changed.'
      setBasePerson(fresh)
      onReloaded?.(fresh)
      setConflict({ phase: 'stale', reason, changes, currentSnapshot: describePersonSnapshot(fresh, fresh.today), matchesDraft })
    } catch (err) {
      if (ctrl.signal.aborted) return
      const info = personalErrorText(err, 'could not reload the current person record.')
      setConflict(info.notFound
        ? { phase: 'gone', reason, changes: [], currentSnapshot: '', matchesDraft: false }
        : { phase: 'stale', reason, changes: [], currentSnapshot: '', matchesDraft: false, reloadError: info.text })
    }
  }

  const submitCreate = async () => {
    if (unknownCreate) return
    const built = buildPersonCreateInput(draft)
    if (!built.ok) { setError(built.error); return }
    holdFocusForWrite(formRef.current)
    setBusy(true)
    setError('')
    try {
      const created = await createPerson(built.input)
      onSaved(created, true)
    } catch (err) {
      const info = personalErrorText(err, 'could not save this person record.')
      if (info.unknown) {
        submittedCreateNameRef.current = built.input.display_name
        setBusy(false)
        onUnknownWrite?.()
        await reconcileCreatedPerson(built.input.display_name)
        return
      }
      setError(info.text)
    } finally {
      setBusy(false)
    }
  }

  const submitEdit = async () => {
    if (!basePerson || conflict?.phase === 'reloading' || conflict?.phase === 'gone' || conflict?.reloadError) return
    const built = buildPersonUpdatePatch(draft, basePerson)
    if (!built.ok) { setError(built.error); return }
    holdFocusForWrite(formRef.current)
    setBusy(true)
    setError('')
    try {
      const updated = await updatePerson(basePerson.id, basePerson.version, built.patch)
      onSaved(updated, false)
    } catch (err) {
      const info = personalErrorText(err, 'could not confirm this update. reload before retrying.')
      if (info.conflict || info.unknown) {
        setBusy(false)
        await reloadCurrentPerson(basePerson, draft, info.unknown ? 'unknown' : 'conflict')
        return
      }
      if (info.notFound) {
        setConflict({ phase: 'gone', reason: 'conflict', changes: [], currentSnapshot: '', matchesDraft: false })
        return
      }
      setError(info.text)
    } finally {
      setBusy(false)
    }
  }

  const gone = conflict?.phase === 'gone'
  const stale = conflict?.phase === 'stale' && !conflict.reloadError
  const submitDisabled = conflict?.phase === 'reloading' || !!conflict?.reloadError || unknownCreate !== null
  const submitLabel = busy ? 'saving…'
    : gone ? 'create as new person'
    : mode === 'create' ? 'add person'
    : stale ? 'save again'
    : 'save changes'

  return <form ref={formRef} aria-labelledby={titleId} onKeyDown={(e) => cancelOnEscape(e, busy, onCancel)}
    className="grid min-w-0 max-w-reading gap-3 border border-line-strong bg-stripe p-3"
    onSubmit={(event) => {
      event.preventDefault()
      if (busy || unknownCreate) return
      if (mode === 'create' || gone) void submitCreate()
      else void submitEdit()
    }}>
    <div className="flex min-w-0 flex-wrap items-baseline justify-between gap-2">
      <h3 id={titleId} className="m-0 font-mono text-sm font-medium text-fg">
        {mode === 'create' ? 'add person' : `edit ${basePerson?.display_name ?? 'person'}`}
      </h3>
      {mode === 'edit' && basePerson && <span className="font-mono text-2xs text-muted tabular-nums">v{basePerson.version}</span>}
    </div>

    {unknownCreate && <UnknownCreateBanner
      state={unknownCreate}
      listLabel="people"
      singularNoun="person"
      pluralNoun="people"
      busy={busy}
      alertRef={alertRef}
      describe={(row, today) => describePersonSnapshot(row, today ?? hostToday)}
      onRetryRefresh={() => { onUnknownWrite?.(); void reconcileCreatedPerson(submittedCreateNameRef.current) }}
      onConfirmChecked={() => { setUnknownCreate(null); setError(''); requestAnimationFrame(() => nameRef.current?.focus({ preventScroll: true })) }}
      extraActions={onOpenExisting && unknownCreate.phase === 'refreshed' && unknownCreate.matches.length > 0
        ? <Button className={peopleActionStyle} disabled={busy} onClick={() => onOpenExisting(unknownCreate.matches[0])}>
          open “{unknownCreate.matches[0].display_name}”
        </Button>
        : undefined} />}

    {!unknownCreate && <RecordConflictBanner
      conflict={conflict}
      noun="person"
      version={basePerson?.version}
      goneActionText="you can save it as a new person or close"
      busy={busy}
      alertRef={alertRef}
      onUseCurrent={basePerson ? () => {
        setDraft(personToDraft(basePerson))
        setConflict(null)
        setError('')
        requestAnimationFrame(() => nameRef.current?.focus({ preventScroll: true }))
      } : undefined}
      onRetryReload={() => { if (basePerson) void reloadCurrentPerson(basePerson, draft, conflict?.reason ?? 'conflict') }} />}

    <Field label="display name" hint={`required, concise name (max ${MAX_DISPLAY_NAME_CHARS} chars). no phone numbers, emails, or addresses.`}>
      {(id, hintId) => <Input ref={nameRef} id={id} aria-describedby={hintId} className={inputBoxStyle}
        maxLength={MAX_DISPLAY_NAME_CHARS} autoComplete="off" spellCheck={false}
        disabled={busy} value={draft.displayName}
        onChange={(event) => updateField('displayName', event.target.value)} />}
    </Field>

    <Field label="aliases" hint="optional, one per line (up to 10). duplicates are merged case-insensitively.">
      {(id, hintId) => <textarea id={id} aria-describedby={hintId} rows={2} className={textareaBoxStyle}
        placeholder="nickname or alternate name" disabled={busy} value={draft.aliasesText}
        onChange={(event) => updateField('aliasesText', event.target.value)} />}
    </Field>

    <BirthdayFieldset month={draft.birthdayMonth} day={draft.birthdayDay} year={draft.birthdayYear} busy={busy}
      onChange={updateField}
      onClear={() => setDraft((current) => ({ ...current, birthdayMonth: '', birthdayDay: '', birthdayYear: '' }))} />

    <Field label="last contact date" hint={
      mode === 'edit' && basePerson?.last_contact_source
        ? `optional (YYYY-MM-DD, host schedule date). current provenance: ${sourceChannelLabel(basePerson.last_contact_source)} — preserved if date stays unchanged.`
        : 'optional (YYYY-MM-DD, host schedule date). explicit contact only; texting the agent does not update this.'
    }>
      {(id, hintId) => <div className="flex min-w-0 flex-wrap items-center gap-2">
        <Input id={id} aria-describedby={hintId} type="date" className={`${inputBoxStyle} max-w-52`}
          disabled={busy} value={draft.lastContactDate}
          onChange={(event) => updateField('lastContactDate', event.target.value)} />
        {hostToday && <Button className={peopleActionStyle} disabled={busy} onClick={() => updateField('lastContactDate', hostToday)}>
          today
        </Button>}
        {draft.lastContactDate && <Button className={`ghost ${peopleActionStyle}`} disabled={busy}
          onClick={() => updateField('lastContactDate', '')}>
          clear
        </Button>}
      </div>}
    </Field>

    <Field label="contact reminder cadence (days)" hint={`opt-in only (${MIN_CONTACT_INTERVAL_DAYS}–${MAX_CONTACT_INTERVAL_DAYS} days). leave blank to keep contact reminders off.`}>
      {(id, hintId) => <div className="flex min-w-0 flex-wrap items-center gap-2">
        <Input id={id} aria-describedby={hintId} type="number" inputMode="numeric"
          min={MIN_CONTACT_INTERVAL_DAYS} max={MAX_CONTACT_INTERVAL_DAYS} placeholder="off"
          className={`${inputBoxStyle} max-w-36`} disabled={busy} value={draft.contactIntervalDays}
          onChange={(event) => updateField('contactIntervalDays', event.target.value)} />
        {draft.contactIntervalDays && <Button className={`ghost ${peopleActionStyle}`} disabled={busy}
          onClick={() => updateField('contactIntervalDays', '')}>
          turn off
        </Button>}
      </div>}
    </Field>

    {error && <p role="alert" className="m-0 font-mono text-xs text-danger wrap-anywhere">{error}</p>}

    <div className="flex flex-wrap items-center gap-2 pt-1">
      <Button type="submit" className={`primary ${peopleActionStyle}`} busy={busy} disabled={submitDisabled}>
        {submitLabel}
      </Button>
      <Button className={`ghost ${peopleActionStyle}`} disabled={busy} onClick={onCancel}>cancel</Button>
    </div>
  </form>
}

export function CommitmentForm({
  mode,
  personId,
  personName,
  commitment,
  hostToday,
  onSaved,
  onReloaded,
  onUnknownWrite,
  onCancel,
}: {
  mode: 'create' | 'edit'
  personId: string
  personName: string
  commitment?: CommitmentRecord
  hostToday?: string
  onSaved: (saved: CommitmentRecord, created: boolean) => void
  onReloaded?: (fresh: CommitmentRecord) => void
  onUnknownWrite?: () => void
  onCancel: () => void
}) {
  const [draft, setDraft] = useState<CommitmentDraft>(() => commitmentToDraft(commitment))
  const [baseCommitment, setBaseCommitment] = useState<CommitmentRecord | undefined>(commitment)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [conflict, setConflict] = useState<RecordConflict | null>(null)
  const [unknownCreate, setUnknownCreate] = useState<UnknownCreateState<CommitmentRecord> | null>(null)
  const submittedCreateRef = useRef<{ summary: string; direction: CommitmentDirection } | null>(null)

  const formRef = useRef<HTMLFormElement>(null)
  const summaryRef = useRef<HTMLTextAreaElement>(null)
  const alertRef = useRef<HTMLDivElement>(null)
  const reloadCtrlRef = useRef<AbortController | null>(null)
  const directionGroupName = useId()
  const titleId = useId()

  useEffect(() => {
    formRef.current?.scrollIntoView({ block: 'nearest' })
    summaryRef.current?.focus({ preventScroll: true })
    return () => reloadCtrlRef.current?.abort()
  }, [])

  useEffect(() => {
    if (conflict && conflict.phase !== 'reloading' && alertRef.current) {
      alertRef.current.scrollIntoView({ block: 'nearest' })
      focusLanding(alertRef.current)
    }
  }, [conflict?.phase, conflict?.currentSnapshot, conflict?.reloadError])

  useEffect(() => {
    if (unknownCreate && unknownCreate.phase !== 'checking' && alertRef.current) {
      alertRef.current.scrollIntoView({ block: 'nearest' })
      focusLanding(alertRef.current)
    }
  }, [unknownCreate?.phase, unknownCreate?.error, unknownCreate?.matches.length])

  const updateField = <K extends keyof CommitmentDraft>(field: K, value: CommitmentDraft[K]) => {
    setDraft((current) => {
      if (field === 'dueDate' && !value) return { ...current, dueDate: '', dueTime: '' }
      return { ...current, [field]: value }
    })
    setError('')
  }

  const reconcileCreatedCommitment = async (summary: string, direction: CommitmentDirection) => {
    reloadCtrlRef.current?.abort()
    const ctrl = new AbortController()
    reloadCtrlRef.current = ctrl
    const subject = 'this commitment'
    setUnknownCreate({ phase: 'checking', subject, matches: [] })
    try {
      const { matches, today } = await readAllMatchingCommitments(personId, summary, direction, ctrl.signal)
      if (ctrl.signal.aborted) return
      setUnknownCreate({ phase: 'refreshed', subject, matches, today })
    } catch (err) {
      if (ctrl.signal.aborted) return
      const info = personalErrorText(err, 'could not refresh commitments right now.')
      setUnknownCreate({ phase: 'refresh_failed', subject, matches: [], error: info.text })
    }
  }

  const reloadCurrentCommitment = async (
    previous: CommitmentRecord,
    currentDraft: CommitmentDraft,
    reason: 'conflict' | 'unknown' = 'conflict',
  ) => {
    reloadCtrlRef.current?.abort()
    const ctrl = new AbortController()
    reloadCtrlRef.current = ctrl
    setConflict({ phase: 'reloading', reason, changes: [], currentSnapshot: '', matchesDraft: false })
    try {
      const fresh = await readCommitment(previous.id, ctrl.signal)
      if (ctrl.signal.aborted) return
      const changes = describeCommitmentChanges(previous, fresh, hostToday)
      setBaseCommitment(fresh)
      onReloaded?.(fresh)
      if (fresh.status !== 'active') {
        setConflict({ phase: 'locked', reason, changes, currentSnapshot: describeCommitmentSnapshot(fresh, hostToday), matchesDraft: false })
        return
      }
      const patchCheck = buildCommitmentUpdatePatch(currentDraft, fresh)
      const matchesDraft = !patchCheck.ok && patchCheck.error === 'no fields changed.'
      setConflict({ phase: 'stale', reason, changes, currentSnapshot: describeCommitmentSnapshot(fresh, hostToday), matchesDraft })
    } catch (err) {
      if (ctrl.signal.aborted) return
      const info = personalErrorText(err, 'could not reload the current commitment.')
      setConflict(info.notFound
        ? { phase: 'gone', reason, changes: [], currentSnapshot: '', matchesDraft: false }
        : { phase: 'stale', reason, changes: [], currentSnapshot: '', matchesDraft: false, reloadError: info.text })
    }
  }

  const submitCreate = async () => {
    if (unknownCreate) return
    const built = buildCommitmentCreateInput(personId, draft)
    if (!built.ok) { setError(built.error); return }
    holdFocusForWrite(formRef.current)
    setBusy(true)
    setError('')
    try {
      const created = await createCommitment(built.input)
      onSaved(created, true)
    } catch (err) {
      const info = personalErrorText(err, 'could not save this commitment.')
      if (info.unknown) {
        submittedCreateRef.current = { summary: built.input.summary, direction: built.input.direction }
        setBusy(false)
        onUnknownWrite?.()
        await reconcileCreatedCommitment(built.input.summary, built.input.direction)
        return
      }
      setError(info.text)
    } finally {
      setBusy(false)
    }
  }

  const submitEdit = async () => {
    if (!baseCommitment || conflict?.phase === 'reloading' || conflict?.phase === 'locked' || conflict?.phase === 'gone' || conflict?.reloadError) return
    const built = buildCommitmentUpdatePatch(draft, baseCommitment)
    if (!built.ok) { setError(built.error); return }
    holdFocusForWrite(formRef.current)
    setBusy(true)
    setError('')
    try {
      const updated = await updateCommitment(baseCommitment.id, baseCommitment.version, built.patch)
      onSaved(updated, false)
    } catch (err) {
      const info = personalErrorText(err, 'could not confirm this update. reload before retrying.')
      if (info.conflict || info.invalidState || info.unknown) {
        setBusy(false)
        await reloadCurrentCommitment(baseCommitment, draft, info.unknown ? 'unknown' : 'conflict')
        return
      }
      if (info.notFound) {
        setConflict({ phase: 'gone', reason: 'conflict', changes: [], currentSnapshot: '', matchesDraft: false })
        return
      }
      setError(info.text)
    } finally {
      setBusy(false)
    }
  }

  const gone = conflict?.phase === 'gone'
  const locked = conflict?.phase === 'locked'
  const stale = conflict?.phase === 'stale' && !conflict.reloadError
  const submitDisabled = conflict?.phase === 'reloading' || !!conflict?.reloadError || unknownCreate !== null
  const summaryBytes = utf8Bytes(draft.summary.trim())
  const submitLabel = busy ? 'saving…'
    : gone ? 'add as new commitment'
    : mode === 'create' ? 'add commitment'
    : stale ? 'save again'
    : 'save changes'

  return <form ref={formRef} aria-labelledby={titleId} onKeyDown={(e) => cancelOnEscape(e, busy, onCancel)}
    className="grid min-w-0 max-w-reading gap-3 border border-line-strong bg-stripe p-3"
    onSubmit={(event) => {
      event.preventDefault()
      if (busy || locked || unknownCreate) return
      if (mode === 'create' || gone) void submitCreate()
      else void submitEdit()
    }}>
    <div className="flex min-w-0 flex-wrap items-baseline justify-between gap-2">
      <h4 id={titleId} className="m-0 font-mono text-sm font-medium text-fg">
        {mode === 'create' ? `add commitment for ${personName}` : 'edit commitment'}
      </h4>
      {mode === 'edit' && baseCommitment && <span className="font-mono text-2xs text-muted tabular-nums">v{baseCommitment.version}</span>}
    </div>

    {unknownCreate && <UnknownCreateBanner
      state={unknownCreate}
      listLabel="commitments"
      singularNoun="commitment"
      pluralNoun="commitments"
      busy={busy}
      alertRef={alertRef}
      describe={(row, today) => describeCommitmentSnapshot(row, today ?? hostToday)}
      onRetryRefresh={() => {
        onUnknownWrite?.()
        if (submittedCreateRef.current) {
          void reconcileCreatedCommitment(submittedCreateRef.current.summary, submittedCreateRef.current.direction)
        }
      }}
      onConfirmChecked={() => { setUnknownCreate(null); setError(''); requestAnimationFrame(() => summaryRef.current?.focus({ preventScroll: true })) }} />}

    {!unknownCreate && <RecordConflictBanner
      conflict={conflict}
      noun="commitment"
      version={baseCommitment?.version}
      lockedStatus={baseCommitment?.status}
      goneActionText="you can add it as a new commitment or close"
      busy={busy}
      alertRef={alertRef}
      onUseCurrent={baseCommitment ? () => {
        setDraft(commitmentToDraft(baseCommitment))
        setConflict(null)
        setError('')
        requestAnimationFrame(() => summaryRef.current?.focus({ preventScroll: true }))
      } : undefined}
      onRetryReload={() => { if (baseCommitment) void reloadCurrentCommitment(baseCommitment, draft, conflict?.reason ?? 'conflict') }} />}

    <div className="grid min-w-0 gap-1">
      <span className={fieldLabelStyle}>direction</span>
      <div className="min-w-0 [&_.segmented]:flex-wrap max-[700px]:[&_.segmented_label>span]:hidden">
        <Segmented label="commitment direction" name={directionGroupName} value={draft.direction}
          options={directionOptions} onChange={(next) => { if (!busy && !locked) updateField('direction', next) }} />
      </div>
    </div>

    <Field label="summary" hint={
      summaryBytes >= 1000
        ? `${summaryBytes.toLocaleString()} / ${MAX_SUMMARY_BYTES.toLocaleString()} bytes · operational summary only (no raw messages, phone numbers, emails, addresses, or sensitive profiles).`
        : `required (max ${MAX_SUMMARY_CHARS} chars). operational summary only — no raw messages, phone numbers, emails, addresses, or sensitive profiles.`
    }>
      {(id, hintId) => <NameField ref={summaryRef} id={id} aria-describedby={hintId}
        className={inputBoxStyle} maxLength={MAX_SUMMARY_CHARS} placeholder="e.g. send the revised draft"
        readOnly={busy || locked} value={draft.summary}
        onChange={(event) => updateField('summary', event.target.value)} />}
    </Field>

    <div className="grid min-w-0 grid-cols-1 gap-3 min-[560px]:grid-cols-2">
      <Field label="due date (optional)" hint="host schedule date; reminders fire 7d before, 1d before, due day, and +3d overdue.">
        {(id, hintId) => <div className="flex min-w-0 flex-wrap items-center gap-2">
          <Input id={id} aria-describedby={hintId} type="date" className={`${inputBoxStyle} max-w-48`}
            disabled={busy || locked} value={draft.dueDate}
            onChange={(event) => updateField('dueDate', event.target.value)} />
          {draft.dueDate && <Input aria-label="due time (optional)" type="time" className={`${inputBoxStyle} max-w-32`}
            disabled={busy || locked} value={draft.dueTime}
            onChange={(event) => updateField('dueTime', event.target.value)} />}
          {draft.dueDate && <Button className={`ghost ${peopleActionStyle}`} disabled={busy || locked}
            onClick={() => updateField('dueDate', '')}>
            clear
          </Button>}
        </div>}
      </Field>

      <Field label="review date (optional)" hint={
        mode === 'create'
          ? 'if both dates are left blank, review defaults to 7 days from today (no deadline is fabricated).'
          : 'used for undated commitments; clearing due date on an active commitment sets a default review date.'
      }>
        {(id, hintId) => <div className="flex min-w-0 flex-wrap items-center gap-2">
          <Input id={id} aria-describedby={hintId} type="date" className={`${inputBoxStyle} max-w-48`}
            disabled={busy || locked} value={draft.reviewOn}
            onChange={(event) => updateField('reviewOn', event.target.value)} />
          {draft.reviewOn && <Button className={`ghost ${peopleActionStyle}`} disabled={busy || locked}
            onClick={() => updateField('reviewOn', '')}>
            clear
          </Button>}
        </div>}
      </Field>
    </div>

    {mode === 'edit' && !gone && !locked && <Checkbox checked={draft.cancel} disabled={busy}
      onCheckedChange={(checked) => updateField('cancel', checked)}
      label="cancel this commitment (stops reminders; keeps row until deleted)" />}

    {error && <p role="alert" className="m-0 font-mono text-xs text-danger wrap-anywhere">{error}</p>}

    <div className="flex flex-wrap items-center gap-2 pt-1">
      {!locked && <Button type="submit" className={`primary ${peopleActionStyle}`} busy={busy} disabled={submitDisabled}>
        {submitLabel}
      </Button>}
      <Button className={`ghost ${peopleActionStyle}`} disabled={busy} onClick={onCancel}>{locked ? 'close' : 'cancel'}</Button>
    </div>
  </form>
}

const SNOOZE_PRESETS = [3, 7, 14] as const

export function SnoozeForm({
  commitment,
  hostToday,
  onSaved,
  onReloaded,
  onCancel,
}: {
  commitment: CommitmentRecord
  hostToday?: string
  onSaved: (updated: CommitmentRecord) => void
  onReloaded?: (fresh: CommitmentRecord) => void
  onCancel: () => void
}) {
  const [daysText, setDaysText] = useState('7')
  const [base, setBase] = useState<CommitmentRecord>(commitment)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [conflict, setConflict] = useState<RecordConflict | null>(null)

  const formRef = useRef<HTMLFormElement>(null)
  const inputRef = useRef<HTMLInputElement>(null)
  const alertRef = useRef<HTMLDivElement>(null)
  const reloadCtrlRef = useRef<AbortController | null>(null)
  const fieldId = useId()

  useEffect(() => {
    inputRef.current?.focus({ preventScroll: true })
    return () => reloadCtrlRef.current?.abort()
  }, [])

  useEffect(() => {
    if (conflict && conflict.phase !== 'reloading' && alertRef.current) {
      focusLanding(alertRef.current)
    }
  }, [conflict?.phase, conflict?.currentSnapshot, conflict?.reloadError])

  const reloadCurrent = async (previous: CommitmentRecord, reason: 'conflict' | 'unknown' = 'conflict') => {
    reloadCtrlRef.current?.abort()
    const ctrl = new AbortController()
    reloadCtrlRef.current = ctrl
    setConflict({ phase: 'reloading', reason, changes: [], currentSnapshot: '', matchesDraft: false })
    try {
      const fresh = await readCommitment(previous.id, ctrl.signal)
      if (ctrl.signal.aborted) return
      setBase(fresh)
      onReloaded?.(fresh)
      setConflict({
        phase: fresh.status === 'active' ? 'stale' : 'locked',
        reason,
        changes: [],
        currentSnapshot: describeCommitmentSnapshot(fresh, hostToday),
        matchesDraft: false,
      })
    } catch (err) {
      if (ctrl.signal.aborted) return
      const info = personalErrorText(err, 'could not reload this commitment.')
      setConflict(info.notFound
        ? { phase: 'gone', reason, changes: [], currentSnapshot: '', matchesDraft: false }
        : { phase: 'stale', reason, changes: [], currentSnapshot: '', matchesDraft: false, reloadError: info.text })
    }
  }

  const submit = async () => {
    if (busy || conflict?.phase === 'reloading' || conflict?.phase === 'locked' || conflict?.phase === 'gone' || conflict?.reloadError) return
    const checked = validateSnoozeDays(daysText)
    if (!checked.ok) { setError(checked.error); return }
    holdFocusForWrite(formRef.current)
    setBusy(true)
    setError('')
    try {
      const updated = await updateCommitment(base.id, base.version, { snooze_days: checked.days })
      onSaved(updated)
    } catch (err) {
      const info = personalErrorText(err, 'could not snooze this commitment.')
      if (info.conflict || info.invalidState || info.unknown) {
        setBusy(false)
        await reloadCurrent(base, info.unknown ? 'unknown' : 'conflict')
        return
      }
      if (info.notFound) {
        setConflict({ phase: 'gone', reason: 'conflict', changes: [], currentSnapshot: '', matchesDraft: false })
        return
      }
      setError(info.text)
    } finally {
      setBusy(false)
    }
  }

  const parsedDays = validateSnoozeDays(daysText)
  const targetYmd = parsedDays.ok ? snoozeTargetDate(parsedDays.days, hostToday) : ''
  const targetPreview = targetYmd ? formatCalendarDate(targetYmd, hostToday) : ''
  const terminal = conflict?.phase === 'locked' || conflict?.phase === 'gone'
  const stale = conflict?.phase === 'stale' && !conflict.reloadError
  const submitDisabled = conflict?.phase === 'reloading' || !!conflict?.reloadError

  return <form ref={formRef} onKeyDown={(e) => cancelOnEscape(e, busy, onCancel)}
    className="grid min-w-0 max-w-reading gap-2.5 border border-line-strong bg-canvas p-3"
    onSubmit={(event) => { event.preventDefault(); void submit() }}>
    <div className="flex min-w-0 flex-wrap items-baseline justify-between gap-2">
      <label htmlFor={fieldId} className={fieldLabelStyle}>snooze review (days)</label>
      <span className="font-mono text-2xs text-muted tabular-nums">v{base.version}</span>
    </div>

    <RecordConflictBanner
      conflict={conflict}
      noun="commitment"
      version={base.version}
      lockedStatus={base.status}
      goneActionText="close this panel"
      busy={busy}
      alertRef={alertRef}
      onRetryReload={() => void reloadCurrent(base, conflict?.reason ?? 'conflict')} />

    <div className="flex min-w-0 flex-wrap items-center gap-2">
      <Input ref={inputRef} id={fieldId} type="number" inputMode="numeric" min={MIN_SNOOZE_DAYS} max={MAX_SNOOZE_DAYS}
        className={`${inputBoxStyle} max-w-28`} disabled={busy || terminal} value={daysText}
        onChange={(event) => { setDaysText(event.target.value); setError('') }} />
      {SNOOZE_PRESETS.map((days) => <Button key={days} className={peopleActionStyle} disabled={busy || terminal}
        aria-pressed={daysText.trim() === String(days)}
        onClick={() => { setDaysText(String(days)); setError('') }}>
        +{days}d
      </Button>)}
    </div>

    <p className="m-0 font-mono text-2xs text-muted wrap-anywhere">
      {base.due_at
        ? `sets follow-up review date${targetPreview ? ` to ${targetPreview}` : ''}. the stated due date stays unchanged — use edit to move the deadline.`
        : `moves the review reminder${targetPreview ? ` to ${targetPreview}` : ''}.`}
    </p>

    {error && <p role="alert" className="m-0 font-mono text-xs text-danger wrap-anywhere">{error}</p>}

    <div className="flex flex-wrap items-center gap-2">
      {!terminal && <Button type="submit" className={`primary ${peopleActionStyle}`} busy={busy} disabled={submitDisabled}>
        {busy ? 'snoozing…' : stale ? 'snooze again' : 'snooze'}
      </Button>}
      <Button className={`ghost ${peopleActionStyle}`} disabled={busy} onClick={onCancel}>{terminal ? 'close' : 'cancel'}</Button>
    </div>
  </form>
}

export type DeleteRecordTarget =
  | { kind: 'person'; person: PersonRecord; totalCommitments?: number }
  | { kind: 'commitment'; commitment: CommitmentRecord }

export function DeleteRetentionDialog({
  target,
  hostToday,
  onClose,
  onDeletedPerson,
  onDeletedCommitment,
  onReloadedPerson,
  onReloadedCommitment,
  onOpenSavedGroup,
}: {
  target: DeleteRecordTarget | undefined
  hostToday?: string
  onClose: () => void
  onDeletedPerson: (person: PersonRecord, result: PersonDeleteResult | null) => void
  onDeletedCommitment: (commitment: CommitmentRecord, result: CommitmentDeleteResult | null) => void
  onReloadedPerson: (fresh: PersonRecord) => void
  onReloadedCommitment: (fresh: CommitmentRecord) => void
  onOpenSavedGroup: (group: 'people' | 'commitments') => void
}) {
  const [current, setCurrent] = useState<DeleteRecordTarget | undefined>(target)
  const [busy, setBusy] = useState(false)
  const [staleInfo, setStaleInfo] = useState('')
  const [error, setError] = useState('')
  const [needsReload, setNeedsReload] = useState(false)
  const completedRef = useRef(false)
  const reloadCtrlRef = useRef<AbortController | null>(null)

  useEffect(() => {
    setCurrent(target)
    if (target) {
      setError('')
      setStaleInfo('')
      setNeedsReload(false)
      completedRef.current = false
    }
    return () => reloadCtrlRef.current?.abort()
  }, [target])

  const group: 'people' | 'commitments' = current?.kind === 'commitment' ? 'commitments' : 'people'
  const title = current?.kind === 'person' ? 'delete this person record?' : 'delete this commitment?'

  const reloadTarget = async (item: DeleteRecordTarget) => {
    reloadCtrlRef.current?.abort()
    const ctrl = new AbortController()
    reloadCtrlRef.current = ctrl
    setBusy(true)
    setError('')
    setNeedsReload(false)
    try {
      if (item.kind === 'person') {
        const fresh = await readPerson(item.person.id, ctrl.signal)
        if (ctrl.signal.aborted) return
        setCurrent({ kind: 'person', person: fresh, totalCommitments: item.totalCommitments })
        onReloadedPerson(fresh)
        setStaleInfo(`reloaded current person (${describePersonSnapshot(fresh, fresh.today)}). confirm again if you still want to delete it.`)
      } else {
        const fresh = await readCommitment(item.commitment.id, ctrl.signal)
        if (ctrl.signal.aborted) return
        setCurrent({ kind: 'commitment', commitment: fresh })
        onReloadedCommitment(fresh)
        setStaleInfo(`reloaded current commitment (${describeCommitmentSnapshot(fresh, hostToday)}). confirm again if you still want to delete it.`)
      }
    } catch (err) {
      if (ctrl.signal.aborted) return
      const info = personalErrorText(err, 'could not reload this record.')
      if (info.notFound) {
        completedRef.current = true
        onClose()
        if (item.kind === 'person') onDeletedPerson(item.person, null)
        else onDeletedCommitment(item.commitment, null)
        return
      }
      setError(info.text)
      setNeedsReload(true)
    } finally {
      setBusy(false)
    }
  }

  return <Dialog open={!!current} intent="danger" busy={busy}
    title={title}
    finalFocus={(opener) => completedRef.current ? false : (opener ?? false)}
    onOpenChange={(next) => { if (!next) { setError(''); setStaleInfo(''); onClose() } }}
    description={current && <div className="grid gap-2 text-xs">
      {current.kind === 'person' ? <>
        <p className="m-0 text-fg wrap-anywhere">
          deletes structured person “{current.person.display_name}” (v{current.person.version}) from agent.db and cascades linked structured commitments
          {current.person.active_commitments > 0
            ? ` (${current.person.active_commitments} active${current.totalCommitments && current.totalCommitments > current.person.active_commitments ? `, ${current.totalCommitments} total` : ''}; any completed or canceled commitments linked to this person are also deleted).`
            : ' (including any completed or canceled commitments linked to this person).'}
        </p>
      </> : <>
        <p className="m-0 text-fg wrap-anywhere">
          deletes structured commitment “{current.commitment.summary}” for {current.commitment.person_name} (v{current.commitment.version}) from agent.db.
        </p>
      </>}
      <p className="m-0 text-muted wrap-anywhere">
        not erased: {RETAINED_STORES_SUMMARY} follow separate retention and are not removed by deleting this structured row.
      </p>
      <p className="m-0 text-muted wrap-anywhere">
        zeta saved memory is a separate store and is not deleted or merged automatically.
      </p>
    </div>}>
    {(cancel, complete) => <>
      {staleInfo && <p className="m-0 mb-2 font-mono text-xs text-orange wrap-anywhere" role="alert">{staleInfo}</p>}
      {error && <p className="form-error m-0 text-xs text-danger empty:hidden" role="alert">{error}</p>}
      <div className="actions flex flex-wrap items-center gap-2">
        {cancel}
        <Button className={peopleActionStyle} disabled={busy}
          onClick={() => { completedRef.current = true; complete(() => onOpenSavedGroup(group)) }}>
          review saved memory: {group}
        </Button>
        {needsReload && current ? <Button className={peopleActionStyle} busy={busy} onClick={() => void reloadTarget(current)}>
          reload current
        </Button> : <Button className={`danger ${peopleActionStyle}`} busy={busy} failed={!!error} onClick={async () => {
          if (!current || busy) return
          setBusy(true)
          setError('')
          try {
            if (current.kind === 'person') {
              const result = await deletePerson(current.person.id, current.person.version)
              completedRef.current = true
              complete(() => onDeletedPerson(current.person, result))
            } else {
              const result = await deleteCommitment(current.commitment.id, current.commitment.version)
              completedRef.current = true
              complete(() => onDeletedCommitment(current.commitment, result))
            }
          } catch (err) {
            const info = personalErrorText(err, 'could not confirm deletion. reload before retrying.')
            if (info.conflict || info.unknown) {
              setBusy(false)
              await reloadTarget(current)
              return
            }
            if (info.notFound) {
              completedRef.current = true
              complete(() => {
                if (current.kind === 'person') onDeletedPerson(current.person, null)
                else onDeletedCommitment(current.commitment, null)
              })
              return
            }
            setError(info.text)
          } finally {
            setBusy(false)
          }
        }}>
          {busy ? 'deleting…' : staleInfo ? 'delete again' : 'delete'}
        </Button>}
      </div>
    </>}
  </Dialog>
}
