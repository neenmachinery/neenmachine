// Person detail seam for /agent?memory&view=people&person=<id>: person facts, edit/add-commitment forms,
// and generation-safe paginated commitments list for one person (NM-267 S4).
import { type ReactNode, type RefObject, useCallback, useEffect, useId, useRef, useState } from 'react'
import { Link } from 'react-router'
import { openDialog } from '../Dialog'
import { Ago } from '../Time'
import { Button, Facts, focusLanding, StateMessage, StatusBadge } from '../ui'
import {
  type CommitmentRecord,
  type CommitmentsPage,
  type PersonDetail as PersonDetailData,
  type PersonRecord,
  readCommitments,
  readPerson,
} from './agentMainApi'
import {
  birthdayUpcomingLabel,
  cadenceStatus,
  formatBirthday,
  formatCalendarDate,
  memoryUrl,
  personalErrorText,
  sourceChannelLabel,
} from './agentPeopleLogic'
import { CommitmentForm, type DeleteRecordTarget, peopleActionStyle, PersonForm } from './AgentPeopleForms'
import {
  CommitmentRow,
  commitmentSavedMessage,
  filterButtonStyle,
  inlineLinkStyle,
  isPlainClick,
  LoadMoreRow,
  type NoticeBanner,
  type OpenCommitmentState,
  PAGE_LIMIT,
  type PatchRegistry,
  quoteShort,
  type RowScope,
  sectionHeaderStyle,
  StaleBanner,
  type StatusFilter,
  StoreSeparationBar,
  useCompleteCommitment,
} from './AgentPeopleShared'
import { type PaginatedReadResult, usePaginatedRead } from './usePaginatedRead'

function PersonFactsCard({
  person,
  hostToday,
  loading,
  editingPerson,
  creatingCommitment,
  totalCommitments,
  editPersonBtnRef,
  addCommitmentBtnRef,
  onToggleEdit,
  onToggleCreateCommitment,
  onRequestDelete,
}: {
  person: PersonDetailData
  hostToday?: string
  loading: boolean
  editingPerson: boolean
  creatingCommitment: boolean
  totalCommitments?: number
  editPersonBtnRef: RefObject<HTMLButtonElement | null>
  addCommitmentBtnRef: RefObject<HTMLButtonElement | null>
  onToggleEdit: () => void
  onToggleCreateCommitment: () => void
  onRequestDelete: (target: DeleteRecordTarget) => void
}) {
  const bday = formatBirthday(person.birthday_month, person.birthday_day, person.birthday_year, true)
  const bdaySoon = birthdayUpcomingLabel(person.birthday_month, person.birthday_day, hostToday)
  const cadence = cadenceStatus(person.last_contact_date, person.contact_interval_days, hostToday)

  return <>
    <div className={`grid min-w-0 gap-3${loading ? ' opacity-60' : ''}`}>
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        {bdaySoon && <StatusBadge tone="warn">{bdaySoon}</StatusBadge>}
        {cadence.urgent && <StatusBadge tone={cadence.state === 'lapsed' ? 'warn' : 'neutral'}>{cadence.label}</StatusBadge>}
        <StatusBadge tone="neutral">
          {person.active_commitments} active {person.active_commitments === 1 ? 'commitment' : 'commitments'}
        </StatusBadge>
      </div>

      <Facts className="my-0!" rows={[
        ['aliases', person.aliases.length > 0 ? person.aliases.join(', ') : 'none'],
        ['birthday', bday
          ? <>{bday}{person.birthday_month === 2 && person.birthday_day === 29 && <span className="text-muted"> (mar 1 in non-leap years)</span>}</>
          : 'not set'],
        ['last contact', person.last_contact_date
          ? <>{formatCalendarDate(person.last_contact_date, hostToday)}{person.last_contact_source ? ` · source: ${sourceChannelLabel(person.last_contact_source)}` : ''}</>
          : 'not recorded'],
        ['contact cadence', cadence.detail],
        ['updated', <><Ago iso={person.updated_at} /> · created <Ago iso={person.created_at} /></>],
      ]} />

      <div className="flex min-w-0 flex-wrap items-center gap-2 pt-1">
        <Button ref={editPersonBtnRef} className={peopleActionStyle}
          aria-expanded={editingPerson}
          onClick={onToggleEdit}>
          {editingPerson ? 'close edit' : 'edit person'}
        </Button>
        <Button ref={addCommitmentBtnRef} className={`primary ${peopleActionStyle}`}
          aria-expanded={creatingCommitment}
          onClick={onToggleCreateCommitment}>
          {creatingCommitment ? 'close new commitment' : 'add commitment'}
        </Button>
        <Button className={`danger ${peopleActionStyle}`} aria-haspopup="dialog"
          aria-label={`delete ${quoteShort(person.display_name)}`}
          onClick={(event) => openDialog(event, () => onRequestDelete({
            kind: 'person',
            person,
            totalCommitments,
          }))}>
          delete person
        </Button>
      </div>
    </div>
  </>
}

function PersonCommitmentsSection({
  personName,
  commitments,
  hostToday,
  detailStatus,
  completingId,
  openCommitment,
  onStatusChange,
  onStartCreateCommitment,
  onOpenPerson,
  onOpenSavedGroup,
  onComplete,
  onToggleMode,
  onSaved,
  onUnknownWrite,
  onRequestDelete,
  registerRow,
}: {
  personName: string
  commitments: PaginatedReadResult<CommitmentsPage, CommitmentRecord>
  hostToday?: string
  detailStatus: StatusFilter
  completingId: string | null
  openCommitment: OpenCommitmentState
  onStatusChange: (next: StatusFilter) => void
  onStartCreateCommitment: () => void
  onOpenPerson: (personId: string) => void
  onOpenSavedGroup: (group: 'people' | 'commitments') => void
  onComplete: (item: CommitmentRecord) => void
  onToggleMode: (scope: RowScope, id: string, mode: 'edit' | 'snooze' | null, returnFocusEl: HTMLButtonElement | null) => void
  onSaved: (updated: CommitmentRecord, action: 'edit' | 'snooze' | 'recreate') => void
  onUnknownWrite: () => void
  onRequestDelete: (target: DeleteRecordTarget) => void
  registerRow: (id: string, el: HTMLLIElement | null) => void
}) {
  const headingId = useId()
  const errorText = commitments.error ? personalErrorText(commitments.cause, 'cannot load commitments for this person.').text : ''
  const moreError = commitments.moreState === 'failed' ? personalErrorText(commitments.moreCause, 'could not load more commitments.').text : ''

  return <section aria-labelledby={headingId} className="min-w-0">
    <div className={sectionHeaderStyle}>
      <h3 id={headingId} className="m-0 font-mono text-sm font-medium text-fg">
        commitments {commitments.shown && <span className="font-normal text-muted tabular-nums">{commitments.shown.total}</span>}
      </h3>
      <div className="flex min-w-0 flex-wrap items-center gap-1" role="group" aria-label="filter person commitments">
        {(['active', 'completed', 'canceled', 'all'] as const).map((status) => (
          <Button key={status} className={filterButtonStyle} aria-pressed={detailStatus === status}
            onClick={() => onStatusChange(status)}>
            {status}
          </Button>
        ))}
      </div>
      <Link to={memoryUrl({ view: 'saved', group: 'commitments' })}
        className={`ms-auto ${inlineLinkStyle}`}
        onClick={(event) => { if (!isPlainClick(event)) return; event.preventDefault(); onOpenSavedGroup('commitments') }}>
        saved memory: commitments
      </Link>
    </div>

    {commitments.error && !commitments.shown
      ? <StateMessage role="alert" message={errorText}
        action={<Button className={peopleActionStyle} onClick={commitments.retry}>retry</Button>} />
      : !commitments.shown ? <StateMessage message="loading commitments…" />
      : <>
        {commitments.staleError && <StaleBanner what="commitments" detail={errorText} onRetry={commitments.retry} />}
        {commitments.items.length === 0
          ? <StateMessage message={detailStatus === 'active'
            ? `no active commitments for ${personName}.`
            : `no ${detailStatus} commitments for ${personName}.`}
            action={detailStatus === 'active'
              ? <Button className={`primary ${peopleActionStyle}`} onClick={onStartCreateCommitment}>add commitment</Button>
              : <Button className={peopleActionStyle} onClick={() => onStatusChange('active')}>show active</Button>} />
          : <ul className={`m-0 list-none p-0${commitments.refreshing ? ' opacity-60' : ''}`}>
            {commitments.items.map((commitment) => <CommitmentRow key={commitment.id}
              commitment={commitment}
              scope="detail"
              hostToday={hostToday}
              showPersonLink={false}
              busyComplete={completingId === commitment.id}
              openMode={openCommitment?.scope === 'detail' && openCommitment.id === commitment.id ? openCommitment.mode : null}
              onOpenPerson={onOpenPerson}
              onComplete={onComplete}
              onToggleMode={onToggleMode}
              onSaved={onSaved}
              onReloaded={commitments.patchItem}
              onUnknownWrite={onUnknownWrite}
              onRequestDelete={onRequestDelete}
              registerRow={registerRow} />)}
          </ul>}
        {commitments.nextBefore !== null && <LoadMoreRow
          label="commitments"
          loadedCount={commitments.items.length}
          total={commitments.shown.total}
          moreState={commitments.moreState}
          moreError={moreError}
          onLoadMore={() => void commitments.loadOlder()} />}
      </>}
  </section>
}

export function PersonDetail({
  personId,
  refreshTick,
  statusBanner,
  suppressHeadingFocus,
  patchRef,
  onBack,
  onOpenPerson,
  onOpenSavedGroup,
  onRequestDelete,
  onNotice,
  onAnnounce,
  onRefresh,
  onBusyChange,
  onHostToday,
}: {
  personId: string
  refreshTick: number
  statusBanner: ReactNode
  suppressHeadingFocus: boolean
  patchRef: RefObject<PatchRegistry>
  onBack: () => void
  onOpenPerson: (personId: string, keepNotice?: boolean) => void
  onOpenSavedGroup: (group: 'people' | 'commitments') => void
  onRequestDelete: (target: DeleteRecordTarget) => void
  onNotice: (banner: NoticeBanner | undefined) => void
  onAnnounce: (text: string) => void
  onRefresh: () => void
  onBusyChange?: (busy: boolean) => void
  onHostToday: (today: string) => void
}) {
  const [detailStatus, setDetailStatus] = useState<StatusFilter>('active')
  const [detailState, setDetailState] = useState<{
    id: string
    person: PersonDetailData | null
    loading: boolean
    error: string
    notFound: boolean
  }>({ id: personId, person: null, loading: true, error: '', notFound: false })

  const [editingPerson, setEditingPerson] = useState(false)
  const [creatingCommitment, setCreatingCommitment] = useState(false)
  const [openCommitment, setOpenCommitment] = useState<OpenCommitmentState>(null)

  const headingRef = useRef<HTMLHeadingElement>(null)
  const editPersonBtnRef = useRef<HTMLButtonElement>(null)
  const addCommitmentBtnRef = useRef<HTMLButtonElement>(null)
  const commitmentRowRefs = useRef(new Map<string, HTMLLIElement>())

  useEffect(() => {
    if (suppressHeadingFocus) return
    requestAnimationFrame(() => {
      if (headingRef.current) focusLanding(headingRef.current)
    })
  }, [personId, suppressHeadingFocus])

  useEffect(() => {
    const ctrl = new AbortController()
    setDetailState((cur) => cur.id === personId
      ? { ...cur, loading: true, error: '', notFound: false }
      : { id: personId, person: null, loading: true, error: '', notFound: false })
    void readPerson(personId, ctrl.signal).then(
      (detail) => {
        if (ctrl.signal.aborted) return
        setDetailState({ id: personId, person: detail, loading: false, error: '', notFound: false })
      },
      (err) => {
        if (ctrl.signal.aborted) return
        const info = personalErrorText(err, 'cannot load this person right now.')
        const missing = info.notFound || (err instanceof Error && 'code' in err && (err as { code?: string }).code === 'invalid_params')
        setDetailState((cur) => ({ ...cur, id: personId, loading: false, error: info.text, notFound: missing }))
      },
    )
    return () => ctrl.abort()
  }, [personId, refreshTick])

  const commitments = usePaginatedRead({
    scope: `person-commitments:${personId}:${detailStatus}`,
    refreshKey: refreshTick,
    read: (offset, signal) => readCommitments({ person_id: personId, status: detailStatus, limit: PAGE_LIMIT, offset: offset ?? 0 }, signal),
    itemsOf: (page) => page.commitments,
    nextOf: (page) => page.next_offset,
    idOf: (row) => row.id,
  })

  const hostToday = detailState.person?.today ?? commitments.shown?.today
  useEffect(() => { if (hostToday) onHostToday(hostToday) }, [hostToday, onHostToday])
  useEffect(() => { onBusyChange?.(detailState.loading || commitments.busy) }, [detailState.loading, commitments.busy, onBusyChange])

  const patchPerson = useCallback((fresh: PersonRecord) => {
    setDetailState((cur) => cur.person && cur.person.id === fresh.id
      ? { ...cur, person: { ...cur.person, ...fresh } }
      : cur)
  }, [])

  useEffect(() => {
    patchRef.current = { person: patchPerson, commitment: commitments.patchItem }
    return () => { patchRef.current = {} }
  }, [patchRef, patchPerson, commitments.patchItem])

  useEffect(() => {
    if (!commitments.landingId) return
    const id = commitments.landingId
    commitments.clearLanding()
    requestAnimationFrame(() => {
      const el = commitmentRowRefs.current.get(id)
      if (el) focusLanding(el)
    })
  }, [commitments.landingId, commitments.clearLanding])

  const registerCommitmentRow = useCallback((id: string, el: HTMLLIElement | null) => {
    if (el) commitmentRowRefs.current.set(id, el)
    else commitmentRowRefs.current.delete(id)
  }, [])

  const clearOpenIfMatch = useCallback((id: string) => {
    setOpenCommitment((cur) => cur?.id === id ? null : cur)
  }, [])

  const { completingId, complete } = useCompleteCommitment({
    onPatchCommitment: commitments.patchItem,
    onClearOpenIfMatch: clearOpenIfMatch,
    onNotice,
    onAnnounce,
    onRefresh,
  })

  const onToggleCommitmentMode = (scope: RowScope, id: string, mode: 'edit' | 'snooze' | null, returnFocusEl: HTMLButtonElement | null) => {
    setOpenCommitment(mode ? { scope, id, mode } : null)
    if (!mode && returnFocusEl?.isConnected) {
      requestAnimationFrame(() => returnFocusEl.focus({ preventScroll: true }))
    }
  }

  const onCommitmentSaved = (updated: CommitmentRecord, action: 'edit' | 'snooze' | 'recreate') => {
    setOpenCommitment(null)
    commitments.patchItem(updated)
    const msg = commitmentSavedMessage(updated, action)
    onAnnounce(msg)
    onNotice({ tone: 'good', text: msg })
    onRefresh()
  }

  const person = detailState.person

  return <div className="grid min-w-0 gap-0 pb-8">
    <div className="flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-1.5 border-b border-line-strong bg-toolbar px-gutter py-2">
      <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1">
        <Button className={peopleActionStyle} onClick={onBack}>back to people</Button>
        <h2 id="agent-person-detail-title" ref={headingRef} tabIndex={-1}
          className="m-0 min-w-0 font-mono text-base/[22px] font-medium text-fg outline-none wrap-anywhere focus-visible:focus-indicator">
          {person ? person.display_name : 'person record'}
        </h2>
        {person && <span className="font-mono text-2xs text-muted tabular-nums">v{person.version}</span>}
      </div>
      <div className="flex shrink-0 flex-wrap items-center gap-2">
        <Button className={peopleActionStyle} disabled={detailState.loading} onClick={onRefresh}>refresh</Button>
      </div>
    </div>

    <StoreSeparationBar compact onOpenSavedGroup={onOpenSavedGroup} />
    {statusBanner}

    {detailState.notFound ? <StateMessage role="alert"
      message="this person record was not found. it may have been deleted."
      action={<Button className={peopleActionStyle} onClick={onBack}>back to people</Button>} />
      : detailState.error && !person ? <StateMessage role="alert" message={detailState.error}
        action={<Button className={peopleActionStyle} onClick={onRefresh}>retry</Button>} />
      : !person ? <StateMessage message="loading person record…" />
      : <>
        {detailState.error && <StaleBanner what="person record" detail={detailState.error} onRetry={onRefresh} />}

        <div className="grid min-w-0 gap-3 px-gutter py-3">
          <PersonFactsCard
            person={person}
            hostToday={hostToday}
            loading={detailState.loading}
            editingPerson={editingPerson}
            creatingCommitment={creatingCommitment}
            totalCommitments={detailStatus === 'all' ? commitments.shown?.total : undefined}
            editPersonBtnRef={editPersonBtnRef}
            addCommitmentBtnRef={addCommitmentBtnRef}
            onToggleEdit={() => { setEditingPerson((open) => !open); setCreatingCommitment(false) }}
            onToggleCreateCommitment={() => { setCreatingCommitment((open) => !open); setEditingPerson(false) }}
            onRequestDelete={onRequestDelete} />

          {editingPerson && <PersonForm mode="edit" person={person} hostToday={hostToday}
            onSaved={(updated, created) => {
              setEditingPerson(false)
              if (created) {
                const msg = `added ${quoteShort(updated.display_name)} as a new person.`
                onAnnounce(msg)
                onNotice({ tone: 'good', text: msg })
                onRefresh()
                onOpenPerson(updated.id, true)
                return
              }
              patchPerson(updated)
              const msg = `updated ${quoteShort(updated.display_name)} (v${updated.version}).`
              onAnnounce(msg)
              onNotice({ tone: 'good', text: msg })
              onRefresh()
              requestAnimationFrame(() => editPersonBtnRef.current?.focus({ preventScroll: true }))
            }}
            onReloaded={patchPerson}
            onUnknownWrite={onRefresh}
            onOpenExisting={(existing) => {
              setEditingPerson(false)
              onOpenPerson(existing.id)
            }}
            onCancel={() => {
              setEditingPerson(false)
              requestAnimationFrame(() => editPersonBtnRef.current?.focus({ preventScroll: true }))
            }} />}

          {creatingCommitment && <CommitmentForm mode="create" personId={person.id} personName={person.display_name} hostToday={hostToday}
            onSaved={(created) => {
              setCreatingCommitment(false)
              const msg = `added commitment ${quoteShort(created.summary)}.`
              onAnnounce(msg)
              onNotice({ tone: 'good', text: msg })
              onRefresh()
              requestAnimationFrame(() => addCommitmentBtnRef.current?.focus({ preventScroll: true }))
            }}
            onUnknownWrite={onRefresh}
            onCancel={() => {
              setCreatingCommitment(false)
              requestAnimationFrame(() => addCommitmentBtnRef.current?.focus({ preventScroll: true }))
            }} />}
        </div>

        <PersonCommitmentsSection
          personName={person.display_name}
          commitments={commitments}
          hostToday={hostToday}
          detailStatus={detailStatus}
          completingId={completingId}
          openCommitment={openCommitment}
          onStatusChange={setDetailStatus}
          onStartCreateCommitment={() => setCreatingCommitment(true)}
          onOpenPerson={onOpenPerson}
          onOpenSavedGroup={onOpenSavedGroup}
          onComplete={(item) => void complete(item)}
          onToggleMode={onToggleCommitmentMode}
          onSaved={onCommitmentSaved}
          onUnknownWrite={onRefresh}
          onRequestDelete={onRequestDelete}
          registerRow={registerCommitmentRow} />
      </>}
  </div>
}
