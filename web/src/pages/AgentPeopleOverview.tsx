// Overview seam for /agent?memory&view=people: search, complete backend due-soon projection,
// and generation-safe paginated people and commitments lists (NM-267 S4).
import { type ReactNode, type RefObject, useCallback, useEffect, useId, useRef, useState } from 'react'
import { Link } from 'react-router'
import { Ago } from '../Time'
import { Button, focusLanding, Note, SearchField, StateMessage, StatusBadge } from '../ui'
import {
  type CommitmentRecord,
  type CommitmentsPage,
  type PeopleDue,
  type PeoplePage,
  type PersonRecord,
  readCommitments,
  readPeople,
  readPeopleDue,
} from './agentMainApi'
import {
  birthdayUpcomingLabel,
  cadenceStatus,
  formatBirthday,
  formatCalendarDate,
  formatDuePersonAlert,
  MAX_SEARCH_CHARS,
  memoryUrl,
  personalErrorText,
  sourceChannelLabel,
} from './agentPeopleLogic'
import { type DeleteRecordTarget, peopleActionStyle, PersonForm } from './AgentPeopleForms'
import {
  CommitmentRow,
  commitmentSavedMessage,
  type DirectionFilter,
  filterButtonStyle,
  isPlainClick,
  LoadMoreRow,
  type NoticeBanner,
  type OpenCommitmentState,
  PAGE_LIMIT,
  type PatchRegistry,
  quoteShort,
  rowLinkStyle,
  type RowScope,
  sectionHeaderStyle,
  StaleBanner,
  type StatusFilter,
  StoreSeparationBar,
  useCompleteCommitment,
} from './AgentPeopleShared'
import { type PaginatedReadResult, usePaginatedRead } from './usePaginatedRead'

function PersonRow({ person, hostToday, onOpen, registerLink }: {
  person: PersonRecord
  hostToday?: string
  onOpen: (personId: string) => void
  registerLink: (id: string, el: HTMLAnchorElement | null) => void
}) {
  const bday = formatBirthday(person.birthday_month, person.birthday_day, person.birthday_year)
  const bdaySoon = birthdayUpcomingLabel(person.birthday_month, person.birthday_day, hostToday)
  const cadence = cadenceStatus(person.last_contact_date, person.contact_interval_days, hostToday)
  const cadenceTone = cadence.state === 'lapsed' ? 'warn' : 'neutral'

  return <li className="min-w-0">
    <Link ref={(el) => registerLink(person.id, el)} to={memoryUrl({ view: 'people', person: person.id })}
      data-person={person.id} className={rowLinkStyle}
      onClick={(event) => {
        if (!isPlainClick(event)) return
        event.preventDefault()
        onOpen(person.id)
      }}>
      <span className="flex min-w-0 flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
        <span className="flex min-w-0 flex-wrap items-baseline gap-x-2 gap-y-0.5">
          <span className="font-mono text-base/[22px] font-medium text-fg wrap-anywhere">{person.display_name}</span>
          {person.aliases.length > 0 && <span className="font-mono text-xs text-muted wrap-anywhere">
            aka {person.aliases.join(', ')}
          </span>}
        </span>
        <span className="flex shrink-0 flex-wrap items-center gap-1.5 font-mono text-2xs text-muted tabular-nums">
          {person.active_commitments > 0 && <StatusBadge tone="neutral">
            {person.active_commitments} active {person.active_commitments === 1 ? 'commitment' : 'commitments'}
          </StatusBadge>}
          {bdaySoon && <StatusBadge tone="warn">{bdaySoon}</StatusBadge>}
          {cadence.urgent && <StatusBadge tone={cadenceTone}>{cadence.label}</StatusBadge>}
        </span>
      </span>

      <span className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-0.5 font-mono text-2xs text-muted [&_time]:text-2xs">
        {bday && <span>birthday: {bday}</span>}
        <span>
          last contact: {person.last_contact_date
            ? `${formatCalendarDate(person.last_contact_date, hostToday)}${person.last_contact_source ? ` (${sourceChannelLabel(person.last_contact_source)})` : ''}`
            : 'none'}
        </span>
        <span>cadence: {person.contact_interval_days !== null ? `every ${person.contact_interval_days}d` : 'off (opt-in)'}</span>
        <span>updated <Ago iso={person.updated_at} /></span>
        <span className="tabular-nums">v{person.version}</span>
      </span>
    </Link>
  </li>
}

function useDueSoonRead(refreshTick: number) {
  const [retryCount, setRetryCount] = useState(0)
  const [state, setState] = useState<{
    data: PeopleDue | null
    loading: boolean
    error: string
  }>({ data: null, loading: true, error: '' })
  const genRef = useRef(0)

  useEffect(() => {
    const gen = ++genRef.current
    const ctrl = new AbortController()
    setState((cur) => ({ ...cur, loading: true, error: '' }))
    void readPeopleDue(ctrl.signal).then(
      (due) => {
        if (ctrl.signal.aborted || gen !== genRef.current) return
        setState({ data: due, loading: false, error: '' })
      },
      (err) => {
        if (ctrl.signal.aborted || gen !== genRef.current) return
        const info = personalErrorText(err, 'cannot load due soon items right now.')
        setState((cur) => ({ ...cur, loading: false, error: info.text }))
      },
    )
    return () => {
      if (genRef.current === gen) genRef.current = gen + 1
      ctrl.abort()
    }
  }, [refreshTick, retryCount])

  const patchCommitment = useCallback((fresh: CommitmentRecord) => {
    setState((cur) => {
      if (!cur.data) return cur
      const commitments = fresh.status === 'active'
        ? cur.data.commitments.map((c) => c.id === fresh.id ? fresh : c)
        : cur.data.commitments.filter((c) => c.id !== fresh.id)
      return { ...cur, data: { ...cur.data, commitments } }
    })
  }, [])

  const retry = useCallback(() => setRetryCount((n) => n + 1), [])
  return { ...state, retry, patchCommitment }
}

function DueSoonSection({
  due,
  hostToday,
  completingId,
  openCommitment,
  onOpenPerson,
  onComplete,
  onToggleMode,
  onSaved,
  onReloaded,
  onUnknownWrite,
  onRequestDelete,
}: {
  due: ReturnType<typeof useDueSoonRead>
  hostToday?: string
  completingId: string | null
  openCommitment: OpenCommitmentState
  onOpenPerson: (personId: string) => void
  onComplete: (item: CommitmentRecord) => void
  onToggleMode: (scope: RowScope, id: string, mode: 'edit' | 'snooze' | null, returnFocusEl: HTMLButtonElement | null) => void
  onSaved: (updated: CommitmentRecord, action: 'edit' | 'snooze' | 'recreate') => void
  onReloaded: (fresh: CommitmentRecord) => void
  onUnknownWrite: () => void
  onRequestDelete: (target: DeleteRecordTarget) => void
}) {
  const headingId = useId()
  const dueAlerts = due.data?.people_alerts ?? []
  const dueCommitments = due.data?.commitments ?? []
  const dueTotal = dueAlerts.length + dueCommitments.length
  if (!due.error && dueTotal === 0) return null

  return <section aria-labelledby={headingId} className="min-w-0">
    <div className={sectionHeaderStyle}>
      <h2 id={headingId} className="m-0 font-mono text-sm font-medium text-fg">
        due soon {due.data && <span className="font-normal text-muted tabular-nums">{dueTotal}</span>}
      </h2>
      <span className="min-w-0 font-mono text-xs text-muted wrap-anywhere">
        upcoming deadlines, reviews, birthdays within 14 days, and opted-in check-ins.
      </span>
    </div>
    {due.error && !due.data
      ? <StateMessage role="alert" message={due.error} action={<Button className={peopleActionStyle} onClick={due.retry}>retry</Button>} />
      : <>
        {due.error && <StaleBanner what="due soon items" detail={due.error} onRetry={due.retry} />}
        {dueAlerts.length > 0 && <ul className="m-0 list-none p-0">
          {dueAlerts.map((alert) => {
            const badge = formatDuePersonAlert(alert)
            return <li key={`${alert.kind}:${alert.person_id}`} className="min-w-0">
              <Link to={memoryUrl({ view: 'people', person: alert.person_id })}
                className={rowLinkStyle}
                onClick={(event) => {
                  if (!isPlainClick(event)) return
                  event.preventDefault()
                  onOpenPerson(alert.person_id)
                }}>
                <span className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
                  <StatusBadge tone={badge.tone}>{badge.label}</StatusBadge>
                  <span className="font-mono text-sm font-medium text-fg wrap-anywhere">{alert.display_name}</span>
                  {alert.alias && <span className="font-mono text-2xs text-muted wrap-anywhere">
                    ({alert.alias})
                  </span>}
                </span>
              </Link>
            </li>
          })}
        </ul>}
        {dueCommitments.length > 0 && <ul className="m-0 list-none p-0">
          {dueCommitments.map((commitment) => <CommitmentRow key={`due:${commitment.id}`}
            commitment={commitment}
            scope="due"
            hostToday={hostToday}
            showPersonLink
            busyComplete={completingId === commitment.id}
            openMode={openCommitment?.scope === 'due' && openCommitment.id === commitment.id ? openCommitment.mode : null}
            onOpenPerson={onOpenPerson}
            onComplete={onComplete}
            onToggleMode={onToggleMode}
            onSaved={onSaved}
            onReloaded={onReloaded}
            onUnknownWrite={onUnknownWrite}
            onRequestDelete={onRequestDelete} />)}
        </ul>}
      </>}
  </section>
}

function PeopleListSection({
  people,
  refreshTick,
  hostToday,
  trimmed,
  committedQuery,
  onOpenPerson,
  onStartCreate,
  onClearSearch,
  registerPersonLink,
}: {
  people: PaginatedReadResult<PeoplePage, PersonRecord>
  refreshTick: number
  hostToday?: string
  trimmed: string
  committedQuery: string
  onOpenPerson: (personId: string) => void
  onStartCreate: () => void
  onClearSearch: () => void
  registerPersonLink: (id: string, el: HTMLAnchorElement | null) => void
}) {
  const headingId = useId()
  const headingRef = useRef<HTMLHeadingElement>(null)
  const retryFocusRef = useRef<number | null>(null)

  useEffect(() => {
    if (retryFocusRef.current === null) return
    if (committedQuery || retryFocusRef.current !== refreshTick || people.error) {
      retryFocusRef.current = null
      return
    }
    if (!people.value) return
    retryFocusRef.current = null
    const heading = headingRef.current
    // Don't take focus from another control the user moved to while waiting.
    if (heading && heading.ownerDocument.activeElement === heading.ownerDocument.body) focusLanding(heading)
  }, [committedQuery, refreshTick, people.error, people.value])

  const errorText = people.error ? personalErrorText(people.cause, 'cannot load people right now.').text : ''
  const moreError = people.moreState === 'failed' ? personalErrorText(people.moreCause, 'could not load more people.').text : ''

  return <section aria-labelledby={headingId} className="min-w-0">
    <div className={sectionHeaderStyle}>
      <h2 id={headingId} ref={headingRef} tabIndex={-1}
        className="m-0 font-mono text-sm font-medium text-fg outline-none focus-visible:focus-indicator">
        people {people.shown && <span className="font-normal text-muted tabular-nums">{people.shown.total}</span>}
      </h2>
      <span className="min-w-0 font-mono text-xs text-muted wrap-anywhere max-[700px]:hidden">
        select a person to edit dates, cadence, and commitments.
      </span>
    </div>

    {people.error && !people.shown ? <StateMessage role="alert"
      message={errorText}
      action={committedQuery
        ? <Button className={peopleActionStyle} onClick={onClearSearch}>clear search</Button>
        : <Button className={peopleActionStyle} onClick={() => {
          retryFocusRef.current = refreshTick
          people.retry()
        }}>retry</Button>} />
      : !people.shown ? <StateMessage message="loading people…" />
      : <>
        {people.staleError && <StaleBanner what="people" detail={errorText} onRetry={people.retry} />}
        {people.items.length === 0 ? <StateMessage
          message={trimmed
            ? `no people match “${trimmed}”.`
            : 'no structured people records yet. add a person here or mention someone explicitly in a turn.'}
          action={trimmed
            ? <Button className={peopleActionStyle} onClick={onClearSearch}>clear search</Button>
            : <Button className={`primary ${peopleActionStyle}`} onClick={onStartCreate}>add person</Button>} />
          : <ul className={`m-0 list-none p-0${people.refreshing ? ' opacity-60' : ''}`}>
            {people.items.map((person) => <PersonRow key={person.id} person={person} hostToday={hostToday}
              onOpen={onOpenPerson} registerLink={registerPersonLink} />)}
          </ul>}
        {people.nextBefore !== null && <LoadMoreRow
          label="people"
          loadedCount={people.items.length}
          total={people.shown.total}
          moreState={people.moreState}
          moreError={moreError}
          onLoadMore={() => void people.loadOlder()} />}
      </>}
  </section>
}

function CommitmentsListSection({
  commitments,
  hostToday,
  status,
  direction,
  completingId,
  openCommitment,
  onStatusChange,
  onDirectionChange,
  onResetFilters,
  onOpenPerson,
  onComplete,
  onToggleMode,
  onSaved,
  onReloaded,
  onUnknownWrite,
  onRequestDelete,
  registerRow,
}: {
  commitments: PaginatedReadResult<CommitmentsPage, CommitmentRecord>
  hostToday?: string
  status: StatusFilter
  direction: DirectionFilter
  completingId: string | null
  openCommitment: OpenCommitmentState
  onStatusChange: (next: StatusFilter) => void
  onDirectionChange: (next: DirectionFilter) => void
  onResetFilters: () => void
  onOpenPerson: (personId: string) => void
  onComplete: (item: CommitmentRecord) => void
  onToggleMode: (scope: RowScope, id: string, mode: 'edit' | 'snooze' | null, returnFocusEl: HTMLButtonElement | null) => void
  onSaved: (updated: CommitmentRecord, action: 'edit' | 'snooze' | 'recreate') => void
  onReloaded: (fresh: CommitmentRecord) => void
  onUnknownWrite: () => void
  onRequestDelete: (target: DeleteRecordTarget) => void
  registerRow: (id: string, el: HTMLLIElement | null) => void
}) {
  const headingId = useId()
  const errorText = commitments.error ? personalErrorText(commitments.cause, 'cannot load commitments right now.').text : ''
  const moreError = commitments.moreState === 'failed' ? personalErrorText(commitments.moreCause, 'could not load more commitments.').text : ''
  const isDefaultFilter = status === 'active' && direction === 'all'

  return <section aria-labelledby={headingId} className="min-w-0">
    <div className={sectionHeaderStyle}>
      <h2 id={headingId} className="m-0 font-mono text-sm font-medium text-fg">
        commitments {commitments.shown && <span className="font-normal text-muted tabular-nums">{commitments.shown.total}</span>}
      </h2>
      <div className="flex min-w-0 flex-wrap items-center gap-1" role="group" aria-label="commitment status">
        {(['active', 'completed', 'canceled', 'all'] as const).map((item) => (
          <Button key={item} className={filterButtonStyle} aria-pressed={status === item}
            onClick={() => onStatusChange(item)}>
            {item}
          </Button>
        ))}
      </div>
      <div className="flex min-w-0 flex-wrap items-center gap-1" role="group" aria-label="commitment direction">
        {([['all', 'both directions'], ['operator_to_person', 'i promised'], ['person_to_operator', 'they promised']] as const).map(([dir, text]) => (
          <Button key={dir} className={filterButtonStyle} aria-pressed={direction === dir}
            onClick={() => onDirectionChange(dir)}>
            {text}
          </Button>
        ))}
      </div>
    </div>

    {commitments.error && !commitments.shown
      ? <StateMessage role="alert" message={errorText}
        action={<Button className={peopleActionStyle} onClick={commitments.retry}>retry</Button>} />
      : !commitments.shown ? <StateMessage message="loading commitments…" />
      : <>
        {commitments.staleError && <StaleBanner what="commitments" detail={errorText} onRetry={commitments.retry} />}
        {commitments.items.length === 0
          ? <StateMessage message={isDefaultFilter ? 'no active commitments.' : 'no commitments match this filter.'}
            action={!isDefaultFilter
              ? <Button className={peopleActionStyle} onClick={onResetFilters}>show active</Button>
              : undefined} />
          : <ul className={`m-0 list-none p-0${commitments.refreshing ? ' opacity-60' : ''}`}>
            {commitments.items.map((commitment) => <CommitmentRow key={commitment.id}
              commitment={commitment}
              scope="list"
              hostToday={hostToday}
              showPersonLink
              busyComplete={completingId === commitment.id}
              openMode={openCommitment?.scope === 'list' && openCommitment.id === commitment.id ? openCommitment.mode : null}
              onOpenPerson={onOpenPerson}
              onComplete={onComplete}
              onToggleMode={onToggleMode}
              onSaved={onSaved}
              onReloaded={onReloaded}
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

export function PeopleOverview({
  urlQuery,
  refreshTick,
  statusBanner,
  returnFocusPersonId,
  patchRef,
  onSyncQuery,
  onOpenPerson,
  onOpenSavedGroup,
  onRequestDelete,
  onNotice,
  onAnnounce,
  onRefresh,
  onBusyChange,
  onHostToday,
  onReturnFocusHandled,
  home,
}: {
  urlQuery: string
  refreshTick: number
  statusBanner: ReactNode
  returnFocusPersonId: string | null
  patchRef: RefObject<PatchRegistry>
  onSyncQuery: (trimmed: string) => void
  onOpenPerson: (personId: string, keepNotice?: boolean) => void
  onOpenSavedGroup: (group: 'people' | 'commitments') => void
  onRequestDelete: (target: DeleteRecordTarget) => void
  onNotice: (banner: NoticeBanner | undefined) => void
  onAnnounce: (text: string) => void
  onRefresh: () => void
  onBusyChange?: (busy: boolean) => void
  onHostToday: (today: string) => void
  onReturnFocusHandled: () => void
  home: () => void
}) {
  const [searchText, setSearchText] = useState(urlQuery)
  const [committedQuery, setCommittedQuery] = useState(urlQuery.trim())
  const prevUrlQueryRef = useRef(urlQuery)
  const [commitmentStatus, setCommitmentStatus] = useState<StatusFilter>('active')
  const [commitmentDirection, setCommitmentDirection] = useState<DirectionFilter>('all')
  const [creatingPerson, setCreatingPerson] = useState(false)
  const [openCommitment, setOpenCommitment] = useState<OpenCommitmentState>(null)

  const addPersonBtnRef = useRef<HTMLButtonElement>(null)
  const personLinkRefs = useRef(new Map<string, HTMLAnchorElement>())
  const commitmentRowRefs = useRef(new Map<string, HTMLLIElement>())

  useEffect(() => {
    if (urlQuery !== prevUrlQueryRef.current) {
      prevUrlQueryRef.current = urlQuery
      setSearchText(urlQuery)
      setCommittedQuery(urlQuery.trim())
    }
  }, [urlQuery])

  useEffect(() => {
    const trimmed = searchText.trim().slice(0, MAX_SEARCH_CHARS)
    const timer = setTimeout(() => {
      if (trimmed === committedQuery) return
      setCommittedQuery(trimmed)
      prevUrlQueryRef.current = trimmed
      onSyncQuery(trimmed)
    }, 200)
    return () => clearTimeout(timer)
  }, [searchText, committedQuery, onSyncQuery])

  const clearSearch = useCallback(() => {
    setSearchText('')
    setCommittedQuery('')
    prevUrlQueryRef.current = ''
    onSyncQuery('')
  }, [onSyncQuery])

  const due = useDueSoonRead(refreshTick)
  const people = usePaginatedRead({
    scope: `people:${committedQuery}`,
    refreshKey: refreshTick,
    read: (offset, signal) => readPeople({ q: committedQuery || undefined, limit: PAGE_LIMIT, offset: offset ?? 0 }, signal),
    itemsOf: (page) => page.people,
    nextOf: (page) => page.next_offset,
    idOf: (row) => row.id,
  })
  const commitments = usePaginatedRead({
    scope: `commitments:${commitmentStatus}:${commitmentDirection}`,
    refreshKey: refreshTick,
    read: (offset, signal) => readCommitments(
      {
        status: commitmentStatus,
        direction: commitmentDirection === 'all' ? undefined : commitmentDirection,
        limit: PAGE_LIMIT,
        offset: offset ?? 0,
      },
      signal,
    ),
    itemsOf: (page) => page.commitments,
    nextOf: (page) => page.next_offset,
    idOf: (row) => row.id,
  })

  const hostToday = due.data?.today ?? people.shown?.today ?? commitments.shown?.today
  useEffect(() => { if (hostToday) onHostToday(hostToday) }, [hostToday, onHostToday])
  useEffect(() => { onBusyChange?.(people.busy || commitments.busy || due.loading) }, [people.busy, commitments.busy, due.loading, onBusyChange])

  const patchCommitment = useCallback((fresh: CommitmentRecord) => {
    commitments.patchItem(fresh)
    due.patchCommitment(fresh)
  }, [commitments.patchItem, due.patchCommitment])

  useEffect(() => {
    patchRef.current = { person: people.patchItem, commitment: patchCommitment }
    return () => { patchRef.current = {} }
  }, [patchRef, people.patchItem, patchCommitment])

  useEffect(() => {
    if (!returnFocusPersonId || !people.shown) return
    const targetId = returnFocusPersonId
    onReturnFocusHandled()
    requestAnimationFrame(() => {
      const link = personLinkRefs.current.get(targetId)
      if (link?.isConnected) focusLanding(link)
      else home()
    })
  }, [returnFocusPersonId, people.shown, onReturnFocusHandled, home])

  useEffect(() => {
    if (!people.landingId) return
    const id = people.landingId
    people.clearLanding()
    requestAnimationFrame(() => {
      const el = personLinkRefs.current.get(id)
      if (el) focusLanding(el)
    })
  }, [people.landingId, people.clearLanding])

  useEffect(() => {
    if (!commitments.landingId) return
    const id = commitments.landingId
    commitments.clearLanding()
    requestAnimationFrame(() => {
      const el = commitmentRowRefs.current.get(id)
      if (el) focusLanding(el)
    })
  }, [commitments.landingId, commitments.clearLanding])

  const registerPersonLink = useCallback((id: string, el: HTMLAnchorElement | null) => {
    if (el) personLinkRefs.current.set(id, el)
    else personLinkRefs.current.delete(id)
  }, [])

  const registerCommitmentRow = useCallback((id: string, el: HTMLLIElement | null) => {
    if (el) commitmentRowRefs.current.set(id, el)
    else commitmentRowRefs.current.delete(id)
  }, [])

  const clearOpenIfMatch = useCallback((id: string) => {
    setOpenCommitment((cur) => cur?.id === id ? null : cur)
  }, [])

  const { completingId, complete } = useCompleteCommitment({
    onPatchCommitment: patchCommitment,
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
    patchCommitment(updated)
    const msg = commitmentSavedMessage(updated, action)
    onAnnounce(msg)
    onNotice({ tone: 'good', text: msg })
    onRefresh()
  }

  const dueCount = (due.data?.people_alerts.length ?? 0) + (due.data?.commitments.length ?? 0)
  const showCompleteEmptyNote = !committedQuery && due.data !== null && !due.error && !due.loading
    && dueCount === 0 && (due.data.total_people > 0 || due.data.total_active_commitments > 0)

  return <div className="grid min-w-0 gap-0 pb-8">
    <StoreSeparationBar onOpenSavedGroup={onOpenSavedGroup} />

    <div className="flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-2 border-b border-line-soft bg-canvas px-gutter py-2">
      <div className="flex min-w-0 flex-1 flex-wrap items-center gap-2">
        <div className="min-w-0 w-72 max-w-full max-[700px]:w-full [&_.search-field]:w-full">
          <SearchField label="search people by name or alias" placeholder="search name or alias"
            value={searchText} onChange={(val) => setSearchText(val.slice(0, MAX_SEARCH_CHARS))} />
        </div>
        {people.shown && <span role="status" aria-live="polite"
          className="font-mono text-xs text-muted tabular-nums whitespace-nowrap">
          {committedQuery
            ? `${people.shown.total} matching ${people.shown.total === 1 ? 'person' : 'people'}`
            : `${people.shown.total} ${people.shown.total === 1 ? 'person' : 'people'}`}
        </span>}
      </div>
      <div className="flex shrink-0 flex-wrap items-center gap-2">
        <Button ref={addPersonBtnRef} className={`primary ${peopleActionStyle}`}
          aria-expanded={creatingPerson}
          onClick={() => setCreatingPerson((open) => !open)}>
          {creatingPerson ? 'close form' : 'add person'}
        </Button>
        <Button className={peopleActionStyle} disabled={people.busy && commitments.busy && due.loading} onClick={onRefresh}>
          refresh
        </Button>
      </div>
    </div>

    {statusBanner}

    {creatingPerson && <div className="border-b border-line-strong bg-canvas px-gutter py-3">
      <PersonForm mode="create" hostToday={hostToday}
        onSaved={(created) => {
          setCreatingPerson(false)
          const msg = `added ${quoteShort(created.display_name)}.`
          onAnnounce(msg)
          onNotice({ tone: 'good', text: msg })
          onRefresh()
          onOpenPerson(created.id, true)
        }}
        onUnknownWrite={onRefresh}
        onCancel={() => {
          setCreatingPerson(false)
          requestAnimationFrame(() => addPersonBtnRef.current?.focus({ preventScroll: true }))
        }} />
    </div>}

    {!committedQuery && <DueSoonSection
      due={due}
      hostToday={hostToday}
      completingId={completingId}
      openCommitment={openCommitment}
      onOpenPerson={onOpenPerson}
      onComplete={(item) => void complete(item)}
      onToggleMode={onToggleCommitmentMode}
      onSaved={onCommitmentSaved}
      onReloaded={patchCommitment}
      onUnknownWrite={onRefresh}
      onRequestDelete={onRequestDelete} />}

    <PeopleListSection
      people={people}
      refreshTick={refreshTick}
      hostToday={hostToday}
      trimmed={searchText.trim()}
      committedQuery={committedQuery}
      onOpenPerson={onOpenPerson}
      onStartCreate={() => setCreatingPerson(true)}
      onClearSearch={clearSearch}
      registerPersonLink={registerPersonLink} />

    <CommitmentsListSection
      commitments={commitments}
      hostToday={hostToday}
      status={commitmentStatus}
      direction={commitmentDirection}
      completingId={completingId}
      openCommitment={openCommitment}
      onStatusChange={setCommitmentStatus}
      onDirectionChange={setCommitmentDirection}
      onResetFilters={() => { setCommitmentStatus('active'); setCommitmentDirection('all') }}
      onOpenPerson={onOpenPerson}
      onComplete={(item) => void complete(item)}
      onToggleMode={onToggleCommitmentMode}
      onSaved={onCommitmentSaved}
      onReloaded={patchCommitment}
      onUnknownWrite={onRefresh}
      onRequestDelete={onRequestDelete}
      registerRow={registerCommitmentRow} />

    {showCompleteEmptyNote && due.data && (
      <Note className="mx-gutter! my-3! max-w-none! text-xs!">
        nothing due soon across {due.data.total_people} {due.data.total_people === 1 ? 'person' : 'people'} and {due.data.total_active_commitments} active {due.data.total_active_commitments === 1 ? 'commitment' : 'commitments'}.
      </Note>
    )}
  </div>
}
