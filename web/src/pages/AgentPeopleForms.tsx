// Inline forms (create/edit person, create/edit commitment, snooze) with CAS conflict recovery
// and accurate retention delete dialog for /agent?memory&view=people (NM-267 S4).
import { type KeyboardEvent, type ReactNode, useEffect, useId, useRef, useState } from 'react'
import { Dialog } from '../Dialog'
import { Button, Checkbox, composing, Input, NameField, Segmented } from '../ui'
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
  localTodayIso,
  MAX_CONTACT_INTERVAL_DAYS,
  MAX_DISPLAY_NAME_CHARS,
  MAX_SNOOZE_DAYS,
  MAX_SUMMARY_BYTES,
  MAX_SUMMARY_CHARS,
  MIN_BIRTHDAY_YEAR,
  MIN_CONTACT_INTERVAL_DAYS,
  MIN_SNOOZE_DAYS,
  MAX_BIRTHDAY_YEAR,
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

const directionOptions: { value: CommitmentDirection; label: string }[] = [
  { value: 'operator_to_person', label: 'i promised them' },
  { value: 'person_to_operator', label: 'they promised me' },
]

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

type PersonConflict = {
  phase: 'reloading' | 'stale' | 'gone'
  changes: string[]
  currentSnapshot: string
  matchesDraft: boolean
  reloadError?: string
}

export function PersonForm({
  mode,
  person,
  onSaved,
  onReloaded,
  onCancel,
}: {
  mode: 'create' | 'edit'
  person?: PersonRecord
  onSaved: (saved: PersonRecord, created: boolean) => void
  onReloaded?: (fresh: PersonRecord) => void
  onCancel: () => void
}) {
  const [draft, setDraft] = useState<PersonDraft>(() => personToDraft(person))
  const [basePerson, setBasePerson] = useState<PersonRecord | undefined>(person)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [conflict, setConflict] = useState<PersonConflict | null>(null)

  const formRef = useRef<HTMLFormElement>(null)
  const nameRef = useRef<HTMLInputElement>(null)
  const alertRef = useRef<HTMLDivElement>(null)
  const reloadCtrlRef = useRef<AbortController | null>(null)
  const monthId = useId()
  const dayId = useId()
  const yearId = useId()
  const titleId = useId()

  useEffect(() => {
    formRef.current?.scrollIntoView({ block: 'nearest' })
    nameRef.current?.focus({ preventScroll: true })
    return () => reloadCtrlRef.current?.abort()
  }, [])

  useEffect(() => {
    if (conflict && conflict.phase !== 'reloading') {
      alertRef.current?.scrollIntoView({ block: 'nearest' })
      alertRef.current?.focus({ preventScroll: true })
    }
  }, [conflict?.phase, conflict?.currentSnapshot, conflict?.reloadError])

  const updateField = <K extends keyof PersonDraft>(field: K, value: PersonDraft[K]) => {
    setDraft((current) => ({ ...current, [field]: value }))
    setError('')
  }

  const reloadCurrentPerson = async (previous: PersonRecord, currentDraft: PersonDraft) => {
    reloadCtrlRef.current?.abort()
    const ctrl = new AbortController()
    reloadCtrlRef.current = ctrl
    setConflict({ phase: 'reloading', changes: [], currentSnapshot: '', matchesDraft: false })
    try {
      const fresh = await readPerson(previous.id, ctrl.signal)
      if (ctrl.signal.aborted) return
      const changes = describePersonChanges(previous, fresh)
      const patchCheck = buildPersonUpdatePatch(currentDraft, fresh)
      const matchesDraft = !patchCheck.ok && patchCheck.error === 'no fields changed.'
      setBasePerson(fresh)
      onReloaded?.(fresh)
      setConflict({
        phase: 'stale',
        changes,
        currentSnapshot: describePersonSnapshot(fresh),
        matchesDraft,
      })
    } catch (err) {
      if (ctrl.signal.aborted) return
      const info = personalErrorText(err, 'could not reload the current person record.')
      if (info.notFound) {
        setConflict({ phase: 'gone', changes: [], currentSnapshot: '', matchesDraft: false })
      } else {
        setConflict({
          phase: 'stale',
          changes: [],
          currentSnapshot: '',
          matchesDraft: false,
          reloadError: info.text,
        })
      }
    }
  }

  const submitCreate = async () => {
    const built = buildPersonCreateInput(draft)
    if (!built.ok) {
      setError(built.error)
      return
    }
    setBusy(true)
    setError('')
    try {
      const created = await createPerson(built.input)
      onSaved(created, true)
    } catch (err) {
      setError(personalErrorText(err, 'could not save this person record. try again.').text)
    } finally {
      setBusy(false)
    }
  }

  const submitEdit = async () => {
    if (!basePerson || conflict?.phase === 'reloading' || conflict?.phase === 'gone' || conflict?.reloadError) return
    const built = buildPersonUpdatePatch(draft, basePerson)
    if (!built.ok) {
      setError(built.error)
      return
    }
    setBusy(true)
    setError('')
    try {
      const updated = await updatePerson(basePerson.id, basePerson.version, built.patch)
      onSaved(updated, false)
    } catch (err) {
      const info = personalErrorText(err, 'could not confirm this update. reload before retrying.')
      if (info.conflict) {
        setBusy(false)
        await reloadCurrentPerson(basePerson, draft)
        return
      }
      if (info.notFound) {
        setConflict({ phase: 'gone', changes: [], currentSnapshot: '', matchesDraft: false })
        return
      }
      setError(info.text)
    } finally {
      setBusy(false)
    }
  }

  const onKeyDown = (event: KeyboardEvent) => {
    if (event.key !== 'Escape' || composing(event) || event.defaultPrevented || busy) return
    event.preventDefault()
    event.stopPropagation()
    onCancel()
  }

  const hasBirthday = !!(draft.birthdayMonth || draft.birthdayDay || draft.birthdayYear)
  const reloading = conflict?.phase === 'reloading'
  const gone = conflict?.phase === 'gone'
  const stale = conflict?.phase === 'stale' && !conflict.reloadError
  const reloadFailed = !!conflict?.reloadError

  return <form ref={formRef} aria-labelledby={titleId} onKeyDown={onKeyDown}
    className="grid min-w-0 max-w-reading gap-3 border border-line-strong bg-stripe p-3"
    onSubmit={(event) => {
      event.preventDefault()
      if (busy) return
      if (mode === 'create' || gone) void submitCreate()
      else void submitEdit()
    }}>
    <div className="flex min-w-0 flex-wrap items-baseline justify-between gap-2">
      <h3 id={titleId} className="m-0 font-mono text-sm font-medium text-fg">
        {mode === 'create' ? 'add person' : `edit ${basePerson?.display_name ?? 'person'}`}
      </h3>
      {mode === 'edit' && basePerson && <span className="font-mono text-2xs text-muted tabular-nums">v{basePerson.version}</span>}
    </div>

    {reloading && <p role="status" className="m-0 border border-orange bg-canvas px-2.5 py-2 font-mono text-xs text-orange wrap-anywhere">
      this person changed since you opened it. reloading current data — your draft is kept below…
    </p>}

    {stale && basePerson && <div ref={alertRef} tabIndex={-1} role="alert"
      className="grid min-w-0 gap-2 border border-orange bg-canvas px-2.5 py-2 font-mono text-xs text-orange outline-none focus:focus-indicator">
      <p className="m-0 wrap-anywhere">
        this person changed since you opened it (now v{basePerson.version}
        {conflict.changes.length > 0 ? `: ${conflict.changes.join('; ')}` : ''}).
        your draft is kept below.
      </p>
      <p className="m-0 text-muted wrap-anywhere">current record: {conflict.currentSnapshot}</p>
      {conflict.matchesDraft && <p className="m-0 text-fg wrap-anywhere">the reloaded record already matches your draft.</p>}
      <div className="flex flex-wrap items-center gap-2">
        <Button className={peopleActionStyle} disabled={busy} onClick={() => {
          setDraft(personToDraft(basePerson))
          setConflict(null)
          setError('')
          requestAnimationFrame(() => nameRef.current?.focus({ preventScroll: true }))
        }}>
          use current values
        </Button>
      </div>
    </div>}

    {reloadFailed && basePerson && <div ref={alertRef} tabIndex={-1} role="alert"
      className="flex min-w-0 flex-wrap items-center justify-between gap-2 border border-danger bg-canvas px-2.5 py-2 font-mono text-xs text-danger outline-none focus:focus-indicator">
      <span className="min-w-0 flex-1 wrap-anywhere">
        this person changed, and reloading failed: {conflict.reloadError} your draft is kept below.
      </span>
      <Button className={peopleActionStyle} disabled={busy} onClick={() => void reloadCurrentPerson(basePerson, draft)}>
        retry reload
      </Button>
    </div>}

    {gone && <div ref={alertRef} tabIndex={-1} role="alert"
      className="grid min-w-0 gap-1 border border-orange bg-canvas px-2.5 py-2 font-mono text-xs text-orange outline-none focus:focus-indicator">
      <p className="m-0 wrap-anywhere">
        this person record was deleted while you were editing. your draft is kept below — you can save it as a new person or close.
      </p>
    </div>}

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

    <fieldset className="m-0 grid min-w-0 gap-1.5 border-0 p-0">
      <legend className={fieldLabelStyle}>birthday (month and day; year is optional and never inferred)</legend>
      <div className="grid min-w-0 grid-cols-1 gap-2 min-[520px]:grid-cols-[minmax(0,1.4fr)_minmax(0,0.8fr)_minmax(0,1fr)]">
        <div className="grid min-w-0 gap-1">
          <label htmlFor={monthId} className="font-mono text-2xs text-muted">month</label>
          <select id={monthId} className={selectBoxStyle} disabled={busy} value={draft.birthdayMonth}
            onChange={(event) => updateField('birthdayMonth', event.target.value)}>
            <option value="">none</option>
            {MONTH_LONG.map((name, idx) => <option key={name} value={String(idx + 1)}>{`${idx + 1} · ${name}`}</option>)}
          </select>
        </div>
        <div className="grid min-w-0 gap-1">
          <label htmlFor={dayId} className="font-mono text-2xs text-muted">day</label>
          <Input id={dayId} type="number" inputMode="numeric" min={1} max={31} placeholder="1–31"
            className={inputBoxStyle} disabled={busy} value={draft.birthdayDay}
            onChange={(event) => updateField('birthdayDay', event.target.value)} />
        </div>
        <div className="grid min-w-0 gap-1">
          <label htmlFor={yearId} className="font-mono text-2xs text-muted">year (optional)</label>
          <Input id={yearId} type="number" inputMode="numeric" min={MIN_BIRTHDAY_YEAR} max={MAX_BIRTHDAY_YEAR} placeholder="optional"
            className={inputBoxStyle} disabled={busy} value={draft.birthdayYear}
            onChange={(event) => updateField('birthdayYear', event.target.value)} />
        </div>
      </div>
      {hasBirthday && <div>
        <Button className={`ghost ${peopleActionStyle}`} disabled={busy}
          onClick={() => setDraft((current) => ({ ...current, birthdayMonth: '', birthdayDay: '', birthdayYear: '' }))}>
          clear birthday
        </Button>
      </div>}
    </fieldset>

    <Field label="last contact date" hint={
      mode === 'edit' && basePerson?.last_contact_source
        ? `optional (YYYY-MM-DD). current provenance: ${sourceChannelLabel(basePerson.last_contact_source)} — preserved if date stays unchanged.`
        : 'optional (YYYY-MM-DD). explicit contact only; texting the agent does not update this.'
    }>
      {(id, hintId) => <div className="flex min-w-0 flex-wrap items-center gap-2">
        <Input id={id} aria-describedby={hintId} type="date" className={`${inputBoxStyle} max-w-52`}
          disabled={busy} value={draft.lastContactDate}
          onChange={(event) => updateField('lastContactDate', event.target.value)} />
        <Button className={peopleActionStyle} disabled={busy} onClick={() => updateField('lastContactDate', localTodayIso())}>
          today
        </Button>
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
      <Button type="submit" className={`primary ${peopleActionStyle}`} busy={busy} disabled={reloading || reloadFailed}>
        {busy ? 'saving…'
          : gone ? 'create as new person'
          : mode === 'create' ? 'add person'
          : stale ? 'save again'
          : 'save changes'}
      </Button>
      <Button className={`ghost ${peopleActionStyle}`} disabled={busy} onClick={onCancel}>cancel</Button>
    </div>
  </form>
}

type CommitmentConflict = {
  phase: 'reloading' | 'stale' | 'locked' | 'gone'
  changes: string[]
  currentSnapshot: string
  matchesDraft: boolean
  reloadError?: string
}

export function CommitmentForm({
  mode,
  personId,
  personName,
  commitment,
  onSaved,
  onReloaded,
  onCancel,
}: {
  mode: 'create' | 'edit'
  personId: string
  personName: string
  commitment?: CommitmentRecord
  onSaved: (saved: CommitmentRecord, created: boolean) => void
  onReloaded?: (fresh: CommitmentRecord) => void
  onCancel: () => void
}) {
  const [draft, setDraft] = useState<CommitmentDraft>(() => commitmentToDraft(commitment))
  const [baseCommitment, setBaseCommitment] = useState<CommitmentRecord | undefined>(commitment)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [conflict, setConflict] = useState<CommitmentConflict | null>(null)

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
    if (conflict && conflict.phase !== 'reloading') {
      alertRef.current?.scrollIntoView({ block: 'nearest' })
      alertRef.current?.focus({ preventScroll: true })
    }
  }, [conflict?.phase, conflict?.currentSnapshot, conflict?.reloadError])

  const updateField = <K extends keyof CommitmentDraft>(field: K, value: CommitmentDraft[K]) => {
    setDraft((current) => {
      if (field === 'dueDate' && !value) return { ...current, dueDate: '', dueTime: '' }
      return { ...current, [field]: value }
    })
    setError('')
  }

  const reloadCurrentCommitment = async (previous: CommitmentRecord, currentDraft: CommitmentDraft) => {
    reloadCtrlRef.current?.abort()
    const ctrl = new AbortController()
    reloadCtrlRef.current = ctrl
    setConflict({ phase: 'reloading', changes: [], currentSnapshot: '', matchesDraft: false })
    try {
      const fresh = await readCommitment(previous.id, ctrl.signal)
      if (ctrl.signal.aborted) return
      const changes = describeCommitmentChanges(previous, fresh)
      setBaseCommitment(fresh)
      onReloaded?.(fresh)
      if (fresh.status !== 'active') {
        setConflict({
          phase: 'locked',
          changes,
          currentSnapshot: describeCommitmentSnapshot(fresh),
          matchesDraft: false,
        })
        return
      }
      const patchCheck = buildCommitmentUpdatePatch(currentDraft, fresh)
      const matchesDraft = !patchCheck.ok && patchCheck.error === 'no fields changed.'
      setConflict({
        phase: 'stale',
        changes,
        currentSnapshot: describeCommitmentSnapshot(fresh),
        matchesDraft,
      })
    } catch (err) {
      if (ctrl.signal.aborted) return
      const info = personalErrorText(err, 'could not reload the current commitment.')
      if (info.notFound) {
        setConflict({ phase: 'gone', changes: [], currentSnapshot: '', matchesDraft: false })
      } else {
        setConflict({
          phase: 'stale',
          changes: [],
          currentSnapshot: '',
          matchesDraft: false,
          reloadError: info.text,
        })
      }
    }
  }

  const submitCreate = async () => {
    const built = buildCommitmentCreateInput(personId, draft)
    if (!built.ok) {
      setError(built.error)
      return
    }
    setBusy(true)
    setError('')
    try {
      const created = await createCommitment(built.input)
      onSaved(created, true)
    } catch (err) {
      setError(personalErrorText(err, 'could not save this commitment. try again.').text)
    } finally {
      setBusy(false)
    }
  }

  const submitEdit = async () => {
    if (!baseCommitment || conflict?.phase === 'reloading' || conflict?.phase === 'locked' || conflict?.phase === 'gone' || conflict?.reloadError) return
    const built = buildCommitmentUpdatePatch(draft, baseCommitment)
    if (!built.ok) {
      setError(built.error)
      return
    }
    setBusy(true)
    setError('')
    try {
      const updated = await updateCommitment(baseCommitment.id, baseCommitment.version, built.patch)
      onSaved(updated, false)
    } catch (err) {
      const info = personalErrorText(err, 'could not confirm this update. reload before retrying.')
      if (info.conflict || info.invalidState) {
        setBusy(false)
        await reloadCurrentCommitment(baseCommitment, draft)
        return
      }
      if (info.notFound) {
        setConflict({ phase: 'gone', changes: [], currentSnapshot: '', matchesDraft: false })
        return
      }
      setError(info.text)
    } finally {
      setBusy(false)
    }
  }

  const onKeyDown = (event: KeyboardEvent) => {
    if (event.key !== 'Escape' || composing(event) || event.defaultPrevented || busy) return
    event.preventDefault()
    event.stopPropagation()
    onCancel()
  }

  const reloading = conflict?.phase === 'reloading'
  const gone = conflict?.phase === 'gone'
  const locked = conflict?.phase === 'locked'
  const stale = conflict?.phase === 'stale' && !conflict.reloadError
  const reloadFailed = !!conflict?.reloadError
  const summaryBytes = utf8Bytes(draft.summary.trim())

  return <form ref={formRef} aria-labelledby={titleId} onKeyDown={onKeyDown}
    className="grid min-w-0 max-w-reading gap-3 border border-line-strong bg-stripe p-3"
    onSubmit={(event) => {
      event.preventDefault()
      if (busy || locked) return
      if (mode === 'create' || gone) void submitCreate()
      else void submitEdit()
    }}>
    <div className="flex min-w-0 flex-wrap items-baseline justify-between gap-2">
      <h4 id={titleId} className="m-0 font-mono text-sm font-medium text-fg">
        {mode === 'create' ? `add commitment for ${personName}` : 'edit commitment'}
      </h4>
      {mode === 'edit' && baseCommitment && <span className="font-mono text-2xs text-muted tabular-nums">v{baseCommitment.version}</span>}
    </div>

    {reloading && <p role="status" className="m-0 border border-orange bg-canvas px-2.5 py-2 font-mono text-xs text-orange wrap-anywhere">
      this commitment changed since you opened it. reloading current data — your draft is kept below…
    </p>}

    {stale && baseCommitment && <div ref={alertRef} tabIndex={-1} role="alert"
      className="grid min-w-0 gap-2 border border-orange bg-canvas px-2.5 py-2 font-mono text-xs text-orange outline-none focus:focus-indicator">
      <p className="m-0 wrap-anywhere">
        this commitment changed since you opened it (now v{baseCommitment.version}
        {conflict.changes.length > 0 ? `: ${conflict.changes.join('; ')}` : ''}).
        your draft is kept below.
      </p>
      <p className="m-0 text-muted wrap-anywhere">current record: {conflict.currentSnapshot}</p>
      {conflict.matchesDraft && <p className="m-0 text-fg wrap-anywhere">the reloaded record already matches your draft.</p>}
      <div className="flex flex-wrap items-center gap-2">
        <Button className={peopleActionStyle} disabled={busy} onClick={() => {
          setDraft(commitmentToDraft(baseCommitment))
          setConflict(null)
          setError('')
          requestAnimationFrame(() => summaryRef.current?.focus({ preventScroll: true }))
        }}>
          use current values
        </Button>
      </div>
    </div>}

    {locked && baseCommitment && <div ref={alertRef} tabIndex={-1} role="alert"
      className="grid min-w-0 gap-1 border border-orange bg-canvas px-2.5 py-2 font-mono text-xs text-orange outline-none focus:focus-indicator">
      <p className="m-0 wrap-anywhere">
        this commitment is now {baseCommitment.status} (v{baseCommitment.version}) and can no longer be edited. your draft is kept below for reference.
      </p>
      <p className="m-0 text-muted wrap-anywhere">current record: {conflict.currentSnapshot}</p>
    </div>}

    {reloadFailed && baseCommitment && <div ref={alertRef} tabIndex={-1} role="alert"
      className="flex min-w-0 flex-wrap items-center justify-between gap-2 border border-danger bg-canvas px-2.5 py-2 font-mono text-xs text-danger outline-none focus:focus-indicator">
      <span className="min-w-0 flex-1 wrap-anywhere">
        this commitment changed, and reloading failed: {conflict.reloadError} your draft is kept below.
      </span>
      <Button className={peopleActionStyle} disabled={busy} onClick={() => void reloadCurrentCommitment(baseCommitment, draft)}>
        retry reload
      </Button>
    </div>}

    {gone && <div ref={alertRef} tabIndex={-1} role="alert"
      className="grid min-w-0 gap-1 border border-orange bg-canvas px-2.5 py-2 font-mono text-xs text-orange outline-none focus:focus-indicator">
      <p className="m-0 wrap-anywhere">
        this commitment was deleted while you were editing. your draft is kept below — you can add it as a new commitment or close.
      </p>
    </div>}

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
      <Field label="due date (optional)" hint="stated deadline; reminders fire 7d before, 1d before, due day, and +3d overdue.">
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
      {!locked && <Button type="submit" className={`primary ${peopleActionStyle}`} busy={busy} disabled={reloading || reloadFailed}>
        {busy ? 'saving…'
          : gone ? 'add as new commitment'
          : mode === 'create' ? 'add commitment'
          : stale ? 'save again'
          : 'save changes'}
      </Button>}
      <Button className={`ghost ${peopleActionStyle}`} disabled={busy} onClick={onCancel}>{locked ? 'close' : 'cancel'}</Button>
    </div>
  </form>
}

const SNOOZE_PRESETS = [3, 7, 14] as const

type SnoozeConflict = {
  phase: 'reloading' | 'stale' | 'locked' | 'gone'
  currentSnapshot: string
  reloadError?: string
}

export function SnoozeForm({
  commitment,
  onSaved,
  onReloaded,
  onCancel,
}: {
  commitment: CommitmentRecord
  onSaved: (updated: CommitmentRecord) => void
  onReloaded?: (fresh: CommitmentRecord) => void
  onCancel: () => void
}) {
  const [daysText, setDaysText] = useState('7')
  const [base, setBase] = useState<CommitmentRecord>(commitment)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [conflict, setConflict] = useState<SnoozeConflict | null>(null)

  const inputRef = useRef<HTMLInputElement>(null)
  const alertRef = useRef<HTMLDivElement>(null)
  const reloadCtrlRef = useRef<AbortController | null>(null)
  const fieldId = useId()

  useEffect(() => {
    inputRef.current?.focus({ preventScroll: true })
    return () => reloadCtrlRef.current?.abort()
  }, [])

  useEffect(() => {
    if (conflict && conflict.phase !== 'reloading') {
      alertRef.current?.focus({ preventScroll: true })
    }
  }, [conflict?.phase, conflict?.currentSnapshot, conflict?.reloadError])

  const reloadCurrent = async (previous: CommitmentRecord) => {
    reloadCtrlRef.current?.abort()
    const ctrl = new AbortController()
    reloadCtrlRef.current = ctrl
    setConflict({ phase: 'reloading', currentSnapshot: '' })
    try {
      const fresh = await readCommitment(previous.id, ctrl.signal)
      if (ctrl.signal.aborted) return
      setBase(fresh)
      onReloaded?.(fresh)
      setConflict({
        phase: fresh.status === 'active' ? 'stale' : 'locked',
        currentSnapshot: describeCommitmentSnapshot(fresh),
      })
    } catch (err) {
      if (ctrl.signal.aborted) return
      const info = personalErrorText(err, 'could not reload this commitment.')
      if (info.notFound) {
        setConflict({ phase: 'gone', currentSnapshot: '' })
      } else {
        setConflict({ phase: 'stale', currentSnapshot: '', reloadError: info.text })
      }
    }
  }

  const submit = async () => {
    if (busy || conflict?.phase === 'reloading' || conflict?.phase === 'locked' || conflict?.phase === 'gone' || conflict?.reloadError) return
    const checked = validateSnoozeDays(daysText)
    if (!checked.ok) {
      setError(checked.error)
      return
    }
    setBusy(true)
    setError('')
    try {
      const updated = await updateCommitment(base.id, base.version, { snooze_days: checked.days })
      onSaved(updated)
    } catch (err) {
      const info = personalErrorText(err, 'could not snooze this commitment.')
      if (info.conflict || info.invalidState) {
        setBusy(false)
        await reloadCurrent(base)
        return
      }
      if (info.notFound) {
        setConflict({ phase: 'gone', currentSnapshot: '' })
        return
      }
      setError(info.text)
    } finally {
      setBusy(false)
    }
  }

  const onKeyDown = (event: KeyboardEvent) => {
    if (event.key !== 'Escape' || composing(event) || event.defaultPrevented || busy) return
    event.preventDefault()
    event.stopPropagation()
    onCancel()
  }

  const parsedDays = validateSnoozeDays(daysText)
  const targetPreview = parsedDays.ok ? formatCalendarDate(snoozeTargetDate(parsedDays.days)) : ''
  const reloading = conflict?.phase === 'reloading'
  const locked = conflict?.phase === 'locked'
  const gone = conflict?.phase === 'gone'
  const stale = conflict?.phase === 'stale' && !conflict.reloadError
  const reloadFailed = !!conflict?.reloadError

  return <form onKeyDown={onKeyDown}
    className="grid min-w-0 max-w-reading gap-2.5 border border-line-strong bg-canvas p-3"
    onSubmit={(event) => { event.preventDefault(); void submit() }}>
    <div className="flex min-w-0 flex-wrap items-baseline justify-between gap-2">
      <label htmlFor={fieldId} className={fieldLabelStyle}>snooze review (days)</label>
      <span className="font-mono text-2xs text-muted tabular-nums">v{base.version}</span>
    </div>

    {reloading && <p role="status" className="m-0 font-mono text-xs text-orange wrap-anywhere">
      this commitment changed. reloading current state — your snooze setting is kept…
    </p>}

    {stale && <div ref={alertRef} tabIndex={-1} role="alert"
      className="grid gap-1 border border-orange bg-stripe px-2.5 py-1.5 font-mono text-xs text-orange outline-none focus:focus-indicator">
      <p className="m-0 wrap-anywhere">
        this commitment changed since you opened it (now v{base.version}). current: {conflict.currentSnapshot}. your snooze choice is kept below.
      </p>
    </div>}

    {locked && <div ref={alertRef} tabIndex={-1} role="alert"
      className="grid gap-1 border border-orange bg-stripe px-2.5 py-1.5 font-mono text-xs text-orange outline-none focus:focus-indicator">
      <p className="m-0 wrap-anywhere">
        this commitment is now {base.status} (v{base.version}) and cannot be snoozed.
      </p>
    </div>}

    {gone && <div ref={alertRef} tabIndex={-1} role="alert"
      className="grid gap-1 border border-orange bg-stripe px-2.5 py-1.5 font-mono text-xs text-orange outline-none focus:focus-indicator">
      <p className="m-0 wrap-anywhere">this commitment was deleted.</p>
    </div>}

    {reloadFailed && <div ref={alertRef} tabIndex={-1} role="alert"
      className="flex flex-wrap items-center justify-between gap-2 border border-danger bg-stripe px-2.5 py-1.5 font-mono text-xs text-danger outline-none focus:focus-indicator">
      <span className="min-w-0 flex-1 wrap-anywhere">{conflict.reloadError}</span>
      <Button className={peopleActionStyle} disabled={busy} onClick={() => void reloadCurrent(base)}>retry reload</Button>
    </div>}

    <div className="flex min-w-0 flex-wrap items-center gap-2">
      <Input ref={inputRef} id={fieldId} type="number" inputMode="numeric" min={MIN_SNOOZE_DAYS} max={MAX_SNOOZE_DAYS}
        className={`${inputBoxStyle} max-w-28`} disabled={busy || locked || gone} value={daysText}
        onChange={(event) => { setDaysText(event.target.value); setError('') }} />
      {SNOOZE_PRESETS.map((days) => <Button key={days} className={peopleActionStyle} disabled={busy || locked || gone}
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
      {!locked && !gone && <Button type="submit" className={`primary ${peopleActionStyle}`} busy={busy} disabled={reloading || reloadFailed}>
        {busy ? 'snoozing…' : stale ? 'snooze again' : 'snooze'}
      </Button>}
      <Button className={`ghost ${peopleActionStyle}`} disabled={busy} onClick={onCancel}>{locked || gone ? 'close' : 'cancel'}</Button>
    </div>
  </form>
}

export type DeleteRecordTarget =
  | { kind: 'person'; person: PersonRecord; totalCommitments?: number }
  | { kind: 'commitment'; commitment: CommitmentRecord }

export function DeleteRetentionDialog({
  target,
  onClose,
  onDeletedPerson,
  onDeletedCommitment,
  onReloadedPerson,
  onReloadedCommitment,
  onOpenSavedGroup,
}: {
  target: DeleteRecordTarget | undefined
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
        setStaleInfo(`this person changed since you opened this dialog (now ${describePersonSnapshot(fresh)}). confirm again if you still want to delete it.`)
      } else {
        const fresh = await readCommitment(item.commitment.id, ctrl.signal)
        if (ctrl.signal.aborted) return
        setCurrent({ kind: 'commitment', commitment: fresh })
        onReloadedCommitment(fresh)
        setStaleInfo(`this commitment changed since you opened this dialog (now ${describeCommitmentSnapshot(fresh)}). confirm again if you still want to delete it.`)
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
            if (info.conflict) {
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
