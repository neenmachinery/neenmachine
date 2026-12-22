// NM-267 S4: structured people and commitments review inside /agent?memory&view=people.
// Stores dates, direction, cadence, and reminder state in agent.db separately from zeta saved memory;
// never merges or silently overwrites saved memory and links only to saved-memory groups for manual review.
import { type ReactNode, useCallback, useEffect, useId, useMemo, useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router'
import { openDialog } from '../Dialog'
import { Ago } from '../Time'
import { Button, Facts, focusLanding, Note, SearchField, StateMessage, StatusBadge } from '../ui'
import { useUrlParams } from '../urlParams'
import {
  type CommitmentDeleteResult,
  type CommitmentDirection,
  type CommitmentRecord,
  type CommitmentStatus,
  completeCommitment,
  type PersonDeleteResult,
  type PersonDetail,
  type PersonRecord,
  readCommitment,
  readCommitments,
  readPeople,
  readPerson,
} from './agentMainApi'
import {
  birthdayUpcomingLabel,
  cadenceStatus,
  collectDueSoonPeople,
  commitmentScheduleInfo,
  directionLabel,
  formatBirthday,
  formatTimestampDate,
  MAX_SEARCH_CHARS,
  memoryUrl,
  personalErrorText,
  sourceChannelLabel,
} from './agentPeopleLogic'
import {
  CommitmentForm,
  type DeleteRecordTarget,
  DeleteRetentionDialog,
  peopleActionStyle,
  PersonForm,
  SnoozeForm,
} from './AgentPeopleForms'

const PAGE_LIMIT = 100
const sectionHeaderStyle = 'sticky top-0 z-[2] flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 border-y border-line-strong bg-toolbar px-gutter py-2 max-[700px]:py-1.5'
const inlineLinkStyle = 'inline-flex min-h-target-pointer min-w-target-pointer touch-manipulation items-center font-mono text-xs text-fg underline decoration-line-strong underline-offset-[.2em] outline-none hover:decoration-current focus-visible:focus-indicator pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse max-[700px]:min-h-target-coarse max-[700px]:min-w-target-coarse'
const filterButtonStyle = 'ghost h-target-pointer min-h-target-pointer min-w-target-pointer max-[700px]:min-h-target-coarse max-[700px]:min-w-target-coarse pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse'
const rowLinkStyle = 'grid min-w-0 grid-cols-[minmax(0,1fr)] min-h-[47px] gap-1 border-b border-line-soft bg-canvas px-gutter py-2.5 text-fg no-underline outline-none focus-visible:z-[1] focus-visible:focus-indicator focus-visible:-outline-offset-2 [@media(hover:hover)_and_(pointer:fine)]:hover:bg-hover pointer-coarse:min-h-target-coarse'

type StatusFilter = CommitmentStatus | 'all'
type DirectionFilter = CommitmentDirection | 'all'
type RowScope = 'due' | 'list' | 'detail'

type NoticeBanner = {
  tone: 'good' | 'warn' | 'danger'
  text: string
  savedGroup?: 'people' | 'commitments'
}

function quoteShort(text: string): string {
  const cleaned = text.replace(/\s+/g, ' ').trim()
  if (cleaned.length <= 64) return `“${cleaned}”`
  return `“${cleaned.slice(0, 64).trimEnd()}…”`
}

function StaleBanner({ what, detail, onRetry }: { what: string; detail: string; onRetry: () => void }) {
  return <div role="alert"
    className="mx-gutter my-2 flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-1.5 border border-orange bg-stripe px-3 py-2 font-mono text-xs text-orange">
    <span className="min-w-0 flex-1 wrap-anywhere">showing last loaded {what} — {detail}</span>
    <Button className={peopleActionStyle} onClick={onRetry}>retry</Button>
  </div>
}

const isPlainClick = (event: { metaKey: boolean; ctrlKey: boolean; shiftKey: boolean; altKey: boolean; button: number }) =>
  !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey && event.button === 0

function StoreSeparationBar({ onOpenSavedGroup, compact = false }: {
  onOpenSavedGroup: (group: 'people' | 'commitments') => void
  compact?: boolean
}) {
  return <div className="flex min-w-0 flex-wrap items-center justify-between gap-x-4 gap-y-1 border-b border-line-soft bg-stripe px-gutter py-2 font-mono text-xs">
    <p className="m-0 min-w-0 flex-1 text-muted wrap-anywhere">
      <span className="font-medium text-fg">reminders and dates</span>
      {' · '}
      {compact
        ? 'structured record in agent.db; zeta saved memory is separate and never merged automatically.'
        : 'structured operational state in agent.db. narrative context stays separately in zeta saved memory — changes here never merge or overwrite saved memory.'}
    </p>
    <div className="flex shrink-0 flex-wrap items-center gap-x-3 gap-y-1">
      <Link to={memoryUrl({ view: 'saved', group: 'people' })} className={inlineLinkStyle}
        onClick={(event) => { if (!isPlainClick(event)) return; event.preventDefault(); onOpenSavedGroup('people') }}>
        saved memory: people
      </Link>
      <Link to={memoryUrl({ view: 'saved', group: 'commitments' })} className={inlineLinkStyle}
        onClick={(event) => { if (!isPlainClick(event)) return; event.preventDefault(); onOpenSavedGroup('commitments') }}>
        saved memory: commitments
      </Link>
    </div>
  </div>
}

function CommitmentRow({
  commitment,
  scope,
  showPersonLink,
  busyComplete,
  openMode,
  onOpenPerson,
  onComplete,
  onToggleMode,
  onSaved,
  onReloaded,
  onRequestDelete,
  registerRow,
}: {
  commitment: CommitmentRecord
  scope: RowScope
  showPersonLink: boolean
  busyComplete: boolean
  openMode: 'edit' | 'snooze' | null
  onOpenPerson: (personId: string) => void
  onComplete: (commitment: CommitmentRecord) => void
  onToggleMode: (scope: RowScope, id: string, mode: 'edit' | 'snooze' | null, returnFocusEl: HTMLButtonElement | null) => void
  onSaved: (updated: CommitmentRecord, action: 'edit' | 'snooze' | 'recreate') => void
  onReloaded: (fresh: CommitmentRecord) => void
  onRequestDelete: (target: DeleteRecordTarget) => void
  registerRow?: (id: string, el: HTMLLIElement | null) => void
}) {
  const editBtnRef = useRef<HTMLButtonElement>(null)
  const snoozeBtnRef = useRef<HTMLButtonElement>(null)
  const schedule = commitmentScheduleInfo(commitment)
  const active = commitment.status === 'active'

  return <li ref={(el) => registerRow?.(commitment.id, el)} tabIndex={-1} data-commitment={commitment.id}
    className="grid min-w-0 gap-2 border-b border-line-soft bg-canvas px-gutter py-2.5 outline-none focus-visible:focus-indicator focus-visible:-outline-offset-2 odd:bg-stripe">
    <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 font-mono text-2xs text-muted">
      <StatusBadge tone={schedule.tone}>{schedule.label}</StatusBadge>
      <StatusBadge tone="neutral">{directionLabel(commitment.direction)}</StatusBadge>
      {schedule.secondary && <span className="wrap-anywhere">{schedule.secondary}</span>}
      {showPersonLink && <Link to={memoryUrl({ view: 'people', person: commitment.person_id })}
        className={inlineLinkStyle}
        onClick={(event) => { if (!isPlainClick(event)) return; event.preventDefault(); onOpenPerson(commitment.person_id) }}>
        {commitment.person_name}
      </Link>}
    </div>

    <p className="m-0 font-mono text-base/[22px] text-fg wrap-anywhere">{commitment.summary}</p>

    <div className="flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-1">
      <span className="min-w-0 font-mono text-2xs text-muted wrap-anywhere [&_time]:text-2xs">
        source: {sourceChannelLabel(commitment.source_channel)}
        {commitment.source_event_id && <> · event {commitment.source_event_id}</>}
        {commitment.completed_at && <> · completed <Ago iso={commitment.completed_at} /></>}
        {' · '}updated <Ago iso={commitment.updated_at} />
        {' · '}v{commitment.version}
      </span>

      <div className="flex shrink-0 flex-wrap items-center gap-1.5">
        {active && <>
          <Button className={peopleActionStyle} busy={busyComplete}
            aria-label={`complete ${quoteShort(commitment.summary)}`}
            onClick={() => onComplete(commitment)}>
            {busyComplete ? 'completing…' : 'complete'}
          </Button>
          <Button ref={snoozeBtnRef} className={peopleActionStyle}
            aria-expanded={openMode === 'snooze'}
            aria-label={`snooze ${quoteShort(commitment.summary)}`}
            onClick={() => onToggleMode(scope, commitment.id, openMode === 'snooze' ? null : 'snooze', snoozeBtnRef.current)}>
            snooze
          </Button>
          <Button ref={editBtnRef} className={peopleActionStyle}
            aria-expanded={openMode === 'edit'}
            aria-label={`edit ${quoteShort(commitment.summary)}`}
            onClick={() => onToggleMode(scope, commitment.id, openMode === 'edit' ? null : 'edit', editBtnRef.current)}>
            edit
          </Button>
        </>}
        <Button className={`danger ${peopleActionStyle}`} aria-haspopup="dialog"
          aria-label={`delete ${quoteShort(commitment.summary)}`}
          onClick={(event) => openDialog(event, () => onRequestDelete({ kind: 'commitment', commitment }))}>
          delete
        </Button>
      </div>
    </div>

    {openMode === 'snooze' && <SnoozeForm commitment={commitment}
      onSaved={(updated) => onSaved(updated, 'snooze')}
      onReloaded={onReloaded}
      onCancel={() => onToggleMode(scope, commitment.id, null, snoozeBtnRef.current)} />}

    {openMode === 'edit' && <CommitmentForm mode="edit" personId={commitment.person_id} personName={commitment.person_name}
      commitment={commitment}
      onSaved={(updated, created) => onSaved(updated, created ? 'recreate' : 'edit')}
      onReloaded={onReloaded}
      onCancel={() => onToggleMode(scope, commitment.id, null, editBtnRef.current)} />}
  </li>
}

function PersonRow({ person, onOpen, registerLink }: {
  person: PersonRecord
  onOpen: (personId: string) => void
  registerLink: (id: string, el: HTMLAnchorElement | null) => void
}) {
  const bday = formatBirthday(person.birthday_month, person.birthday_day, person.birthday_year)
  const bdaySoon = birthdayUpcomingLabel(person.birthday_month, person.birthday_day)
  const cadence = cadenceStatus(person.last_contact_at, person.contact_interval_days)
  const cadenceTone = cadence.state === 'lapsed' ? 'warn' : cadence.state === 'soon' ? 'neutral' : 'neutral'

  return <li className="min-w-0">
    <Link ref={(el) => registerLink(person.id, el)} to={memoryUrl({ view: 'people', person: person.id })}
      data-person={person.id} className={rowLinkStyle}
      onClick={(event) => {
        if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) return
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
          last contact: {person.last_contact_at
            ? `${formatTimestampDate(person.last_contact_at)}${person.last_contact_source ? ` (${sourceChannelLabel(person.last_contact_source)})` : ''}`
            : 'none'}
        </span>
        <span>cadence: {person.contact_interval_days !== null ? `every ${person.contact_interval_days}d` : 'off (opt-in)'}</span>
        <span>updated <Ago iso={person.updated_at} /></span>
        <span className="tabular-nums">v{person.version}</span>
      </span>
    </Link>
  </li>
}

export function AgentPeople({
  onOpenSavedGroup,
  onBusyChange,
  home,
}: {
  onOpenSavedGroup: (group: 'people' | 'commitments') => void
  onBusyChange?: (busy: boolean) => void
  home: () => void
}) {
  const params = useUrlParams()
  const navigate = useNavigate()
  const personId = params.get('person')?.trim() || null
  const urlQuery = params.get('q') ?? ''

  // Search box synced to ?q= with debounce; tracks last list query so returning from detail preserves it.
  const [searchText, setSearchText] = useState(urlQuery)
  const [committedQuery, setCommittedQuery] = useState(urlQuery.trim())
  const lastListQueryRef = useRef(urlQuery.trim())
  const prevUrlQueryRef = useRef(urlQuery)

  useEffect(() => {
    if (urlQuery !== prevUrlQueryRef.current) {
      prevUrlQueryRef.current = urlQuery
      setSearchText(urlQuery)
      setCommittedQuery(urlQuery.trim())
      if (!personId) lastListQueryRef.current = urlQuery.trim()
    }
  }, [urlQuery, personId])

  useEffect(() => {
    if (personId) return
    const trimmed = searchText.trim().slice(0, MAX_SEARCH_CHARS)
    const timer = setTimeout(() => {
      if (trimmed === committedQuery) return
      setCommittedQuery(trimmed)
      lastListQueryRef.current = trimmed
      if (trimmed !== urlQuery.trim()) {
        prevUrlQueryRef.current = trimmed
        navigate(memoryUrl({ view: 'people', q: trimmed }), { replace: true })
      }
    }, 200)
    return () => clearTimeout(timer)
  }, [searchText, committedQuery, urlQuery, personId, navigate])

  // Overview state: people list + commitments list + active commitments for due-soon.
  const [refreshTick, setRefreshTick] = useState(0)
  const triggerRefresh = useCallback(() => setRefreshTick((n) => n + 1), [])

  const [peopleState, setPeopleState] = useState<{
    query: string
    items: PersonRecord[] | null
    total: number
    nextOffset: number | null
    loading: boolean
    loadingMore: boolean
    error: string
    loadMoreError: string
  }>({ query: committedQuery, items: null, total: 0, nextOffset: null, loading: true, loadingMore: false, error: '', loadMoreError: '' })

  const [commitmentStatus, setCommitmentStatus] = useState<StatusFilter>('active')
  const [commitmentDirection, setCommitmentDirection] = useState<DirectionFilter>('all')
  const [commitmentsState, setCommitmentsState] = useState<{
    key: string
    items: CommitmentRecord[] | null
    total: number
    nextOffset: number | null
    loading: boolean
    loadingMore: boolean
    error: string
    loadMoreError: string
  }>({ key: 'active:all', items: null, total: 0, nextOffset: null, loading: true, loadingMore: false, error: '', loadMoreError: '' })

  const [dueActiveCommitments, setDueActiveCommitments] = useState<CommitmentRecord[]>([])

  // Person detail state.
  const [detailStatus, setDetailStatus] = useState<StatusFilter>('active')
  const [detailState, setDetailState] = useState<{
    id: string | null
    person: PersonDetail | null
    loading: boolean
    error: string
    notFound: boolean
  }>({ id: personId, person: null, loading: !!personId, error: '', notFound: false })

  const [detailCommitments, setDetailCommitments] = useState<{
    key: string
    items: CommitmentRecord[] | null
    total: number
    nextOffset: number | null
    loading: boolean
    loadingMore: boolean
    error: string
    loadMoreError: string
  }>({ key: '', items: null, total: 0, nextOffset: null, loading: false, loadingMore: false, error: '', loadMoreError: '' })

  // Interactive panels, notices, and dialogs.
  const [creatingPerson, setCreatingPerson] = useState(false)
  const [editingPerson, setEditingPerson] = useState(false)
  const [creatingCommitment, setCreatingCommitment] = useState(false)
  const [openCommitment, setOpenCommitment] = useState<{ scope: RowScope; id: string; mode: 'edit' | 'snooze' } | null>(null)
  const [completingId, setCompletingId] = useState<string | null>(null)
  const [deleting, setDeleting] = useState<DeleteRecordTarget | undefined>()
  const [notice, setNotice] = useState<NoticeBanner | undefined>()
  const [announcement, setAnnouncement] = useState('')

  const clearSearch = useCallback(() => {
    setSearchText('')
    setCommittedQuery('')
    lastListQueryRef.current = ''
    if (urlQuery.trim()) {
      prevUrlQueryRef.current = ''
      navigate(memoryUrl({ view: 'people' }), { replace: true })
    }
  }, [urlQuery, navigate])

  // Focus refs and race-protection controllers.
  const noticeRef = useRef<HTMLDivElement>(null)
  const detailHeadingRef = useRef<HTMLHeadingElement>(null)
  const addPersonBtnRef = useRef<HTMLButtonElement>(null)
  const editPersonBtnRef = useRef<HTMLButtonElement>(null)
  const addCommitmentBtnRef = useRef<HTMLButtonElement>(null)
  const personLinkRefs = useRef(new Map<string, HTMLAnchorElement>())
  const commitmentRowRefs = useRef(new Map<string, HTMLLIElement>())
  const lastOpenedPersonRef = useRef<string | null>(null)
  const prevPersonIdRef = useRef<string | null>(personId)
  const keepNoticeFocusRef = useRef(false)
  const peopleMoreCtrlRef = useRef<AbortController | null>(null)
  const commitmentsMoreCtrlRef = useRef<AbortController | null>(null)
  const detailMoreCtrlRef = useRef<AbortController | null>(null)
  const peopleGenRef = useRef(0)
  const commitmentsGenRef = useRef(0)
  const detailGenRef = useRef(0)

  const peopleHeadingId = useId()
  const dueHeadingId = useId()
  const commitmentsHeadingId = useId()
  const detailCommitmentsHeadingId = useId()

  const registerPersonLink = useCallback((id: string, el: HTMLAnchorElement | null) => {
    if (el) personLinkRefs.current.set(id, el)
    else personLinkRefs.current.delete(id)
  }, [])

  const registerCommitmentRow = useCallback((id: string, el: HTMLLIElement | null) => {
    if (el) commitmentRowRefs.current.set(id, el)
    else commitmentRowRefs.current.delete(id)
  }, [])

  // Report combined busy state up to AgentMemory's scroll region.
  const anyLoading = personId ? (detailState.loading || detailCommitments.loading) : (peopleState.loading || commitmentsState.loading)
  useEffect(() => { onBusyChange?.(anyLoading) }, [anyLoading, onBusyChange])

  useEffect(() => {
    if (notice) noticeRef.current?.focus({ preventScroll: true })
  }, [notice])

  // Reset per-person forms and manage focus when switching between list and person detail.
  useEffect(() => {
    const prev = prevPersonIdRef.current
    prevPersonIdRef.current = personId
    if (personId && personId !== prev) {
      setCreatingPerson(false)
      setEditingPerson(false)
      setCreatingCommitment(false)
      setOpenCommitment(null)
      setDetailStatus('active')
      const keepNotice = keepNoticeFocusRef.current
      keepNoticeFocusRef.current = false
      if (!keepNotice) {
        requestAnimationFrame(() => {
          if (detailHeadingRef.current) focusLanding(detailHeadingRef.current)
        })
      }
    } else if (!personId && prev) {
      setEditingPerson(false)
      setCreatingCommitment(false)
      setOpenCommitment(null)
      const keepNotice = keepNoticeFocusRef.current
      keepNoticeFocusRef.current = false
      if (!keepNotice) {
        const returnId = lastOpenedPersonRef.current ?? prev
        requestAnimationFrame(() => {
          const link = personLinkRefs.current.get(returnId)
          if (link?.isConnected) focusLanding(link)
          else home()
        })
      }
    }
  }, [personId, home])

  // Cleanup load-more abort controllers on unmount.
  useEffect(() => () => {
    peopleMoreCtrlRef.current?.abort()
    commitmentsMoreCtrlRef.current?.abort()
    detailMoreCtrlRef.current?.abort()
  }, [])

  // Overview: fetch people list.
  useEffect(() => {
    if (personId) return
    peopleMoreCtrlRef.current?.abort()
    const gen = ++peopleGenRef.current
    const ctrl = new AbortController()
    const q = committedQuery
    setPeopleState((cur) => cur.query === q
      ? { ...cur, loading: true, loadingMore: false, error: '', loadMoreError: '' }
      : { query: q, items: null, total: 0, nextOffset: null, loading: true, loadingMore: false, error: '', loadMoreError: '' })
    void readPeople({ q: q || undefined, limit: PAGE_LIMIT, offset: 0 }, ctrl.signal).then(
      (page) => {
        if (ctrl.signal.aborted || gen !== peopleGenRef.current) return
        setPeopleState({
          query: q,
          items: page.people,
          total: page.total,
          nextOffset: page.next_offset,
          loading: false,
          loadingMore: false,
          error: '',
          loadMoreError: '',
        })
      },
      (err) => {
        if (ctrl.signal.aborted || gen !== peopleGenRef.current) return
        const info = personalErrorText(err, 'cannot load people right now.')
        setPeopleState((cur) => ({
          ...cur,
          query: q,
          loading: false,
          loadingMore: false,
          error: info.text,
        }))
      },
    )
    return () => ctrl.abort()
  }, [personId, committedQuery, refreshTick])

  // Overview: fetch commitments list (and active commitments for due-soon).
  useEffect(() => {
    if (personId) return
    commitmentsMoreCtrlRef.current?.abort()
    const gen = ++commitmentsGenRef.current
    const ctrl = new AbortController()
    const filterKey = `${commitmentStatus}:${commitmentDirection}`
    setCommitmentsState((cur) => cur.key === filterKey
      ? { ...cur, loading: true, loadingMore: false, error: '', loadMoreError: '' }
      : { key: filterKey, items: null, total: 0, nextOffset: null, loading: true, loadingMore: false, error: '', loadMoreError: '' })
    void readCommitments(
      {
        status: commitmentStatus,
        direction: commitmentDirection === 'all' ? undefined : commitmentDirection,
        limit: PAGE_LIMIT,
        offset: 0,
      },
      ctrl.signal,
    ).then(
      (page) => {
        if (ctrl.signal.aborted || gen !== commitmentsGenRef.current) return
        setCommitmentsState({
          key: filterKey,
          items: page.commitments,
          total: page.total,
          nextOffset: page.next_offset,
          loading: false,
          loadingMore: false,
          error: '',
          loadMoreError: '',
        })
        if (commitmentStatus === 'active' && commitmentDirection === 'all') {
          setDueActiveCommitments(page.commitments)
        }
      },
      (err) => {
        if (ctrl.signal.aborted || gen !== commitmentsGenRef.current) return
        const info = personalErrorText(err, 'cannot load commitments right now.')
        setCommitmentsState((cur) => ({
          ...cur,
          key: filterKey,
          loading: false,
          loadingMore: false,
          error: info.text,
        }))
      },
    )
    return () => ctrl.abort()
  }, [personId, commitmentStatus, commitmentDirection, refreshTick])

  // When overview commitment filters differ from active/all, still keep due-soon active commitments fresh.
  useEffect(() => {
    if (personId || (commitmentStatus === 'active' && commitmentDirection === 'all')) return
    const ctrl = new AbortController()
    void readCommitments({ status: 'active', limit: PAGE_LIMIT, offset: 0 }, ctrl.signal).then(
      (page) => { if (!ctrl.signal.aborted) setDueActiveCommitments(page.commitments) },
      () => {},
    )
    return () => ctrl.abort()
  }, [personId, commitmentStatus, commitmentDirection, refreshTick])

  // Person detail: fetch person record.
  useEffect(() => {
    if (!personId) return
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
        setDetailState((cur) => ({
          ...cur,
          id: personId,
          loading: false,
          error: info.text,
          notFound: missing,
        }))
      },
    )
    return () => ctrl.abort()
  }, [personId, refreshTick])

  // Person detail: fetch filtered commitments for this person (handles >20 active + completed/canceled).
  useEffect(() => {
    if (!personId) return
    detailMoreCtrlRef.current?.abort()
    const gen = ++detailGenRef.current
    const ctrl = new AbortController()
    const key = `${personId}:${detailStatus}`
    setDetailCommitments((cur) => cur.key === key
      ? { ...cur, loading: true, loadingMore: false, error: '', loadMoreError: '' }
      : { key, items: null, total: 0, nextOffset: null, loading: true, loadingMore: false, error: '', loadMoreError: '' })
    void readCommitments({ person_id: personId, status: detailStatus, limit: PAGE_LIMIT, offset: 0 }, ctrl.signal).then(
      (page) => {
        if (ctrl.signal.aborted || gen !== detailGenRef.current) return
        setDetailCommitments({
          key,
          items: page.commitments,
          total: page.total,
          nextOffset: page.next_offset,
          loading: false,
          loadingMore: false,
          error: '',
          loadMoreError: '',
        })
      },
      (err) => {
        if (ctrl.signal.aborted || gen !== detailGenRef.current) return
        const info = personalErrorText(err, 'cannot load commitments for this person.')
        setDetailCommitments((cur) => ({
          ...cur,
          key,
          loading: false,
          loadingMore: false,
          error: info.text,
        }))
      },
    )
    return () => ctrl.abort()
  }, [personId, detailStatus, refreshTick])

  const loadMorePeople = async () => {
    if (peopleState.loadingMore || peopleState.nextOffset === null) return
    peopleMoreCtrlRef.current?.abort()
    const ctrl = new AbortController()
    peopleMoreCtrlRef.current = ctrl
    const gen = peopleGenRef.current
    const offset = peopleState.nextOffset
    const q = peopleState.query
    setPeopleState((cur) => ({ ...cur, loadingMore: true, loadMoreError: '' }))
    try {
      const page = await readPeople({ q: q || undefined, limit: PAGE_LIMIT, offset }, ctrl.signal)
      if (ctrl.signal.aborted || gen !== peopleGenRef.current) return
      const firstNewId = page.people[0]?.id
      setPeopleState((cur) => {
        const seen = new Set((cur.items ?? []).map((p) => p.id))
        const appended = page.people.filter((p) => !seen.has(p.id))
        return {
          ...cur,
          items: [...(cur.items ?? []), ...appended],
          total: page.total,
          nextOffset: page.next_offset,
          loadingMore: false,
          loadMoreError: '',
        }
      })
      if (page.next_offset === null && firstNewId) {
        requestAnimationFrame(() => {
          const el = personLinkRefs.current.get(firstNewId)
          if (el) focusLanding(el)
        })
      }
    } catch (err) {
      if (ctrl.signal.aborted || gen !== peopleGenRef.current) return
      const info = personalErrorText(err, 'could not load more people.')
      setPeopleState((cur) => ({ ...cur, loadingMore: false, loadMoreError: info.text }))
    }
  }

  const loadMoreCommitments = async () => {
    if (commitmentsState.loadingMore || commitmentsState.nextOffset === null) return
    commitmentsMoreCtrlRef.current?.abort()
    const ctrl = new AbortController()
    commitmentsMoreCtrlRef.current = ctrl
    const gen = commitmentsGenRef.current
    const offset = commitmentsState.nextOffset
    setCommitmentsState((cur) => ({ ...cur, loadingMore: true, loadMoreError: '' }))
    try {
      const page = await readCommitments(
        {
          status: commitmentStatus,
          direction: commitmentDirection === 'all' ? undefined : commitmentDirection,
          limit: PAGE_LIMIT,
          offset,
        },
        ctrl.signal,
      )
      if (ctrl.signal.aborted || gen !== commitmentsGenRef.current) return
      const firstNewId = page.commitments[0]?.id
      setCommitmentsState((cur) => {
        const seen = new Set((cur.items ?? []).map((c) => c.id))
        const appended = page.commitments.filter((c) => !seen.has(c.id))
        return {
          ...cur,
          items: [...(cur.items ?? []), ...appended],
          total: page.total,
          nextOffset: page.next_offset,
          loadingMore: false,
          loadMoreError: '',
        }
      })
      if (page.next_offset === null && firstNewId) {
        requestAnimationFrame(() => {
          const el = commitmentRowRefs.current.get(firstNewId)
          if (el) focusLanding(el)
        })
      }
    } catch (err) {
      if (ctrl.signal.aborted || gen !== commitmentsGenRef.current) return
      const info = personalErrorText(err, 'could not load more commitments.')
      setCommitmentsState((cur) => ({ ...cur, loadingMore: false, loadMoreError: info.text }))
    }
  }

  const loadMoreDetailCommitments = async () => {
    if (!personId || detailCommitments.loadingMore || detailCommitments.nextOffset === null) return
    detailMoreCtrlRef.current?.abort()
    const ctrl = new AbortController()
    detailMoreCtrlRef.current = ctrl
    const gen = detailGenRef.current
    const offset = detailCommitments.nextOffset
    setDetailCommitments((cur) => ({ ...cur, loadingMore: true, loadMoreError: '' }))
    try {
      const page = await readCommitments({ person_id: personId, status: detailStatus, limit: PAGE_LIMIT, offset }, ctrl.signal)
      if (ctrl.signal.aborted || gen !== detailGenRef.current) return
      const firstNewId = page.commitments[0]?.id
      setDetailCommitments((cur) => {
        const seen = new Set((cur.items ?? []).map((c) => c.id))
        const appended = page.commitments.filter((c) => !seen.has(c.id))
        return {
          ...cur,
          items: [...(cur.items ?? []), ...appended],
          total: page.total,
          nextOffset: page.next_offset,
          loadingMore: false,
          loadMoreError: '',
        }
      })
      if (page.next_offset === null && firstNewId) {
        requestAnimationFrame(() => {
          const el = commitmentRowRefs.current.get(firstNewId)
          if (el) focusLanding(el)
        })
      }
    } catch (err) {
      if (ctrl.signal.aborted || gen !== detailGenRef.current) return
      const info = personalErrorText(err, 'could not load more commitments.')
      setDetailCommitments((cur) => ({ ...cur, loadingMore: false, loadMoreError: info.text }))
    }
  }

  const openPerson = (id: string, keepNotice = false) => {
    lastOpenedPersonRef.current = id
    if (keepNotice) keepNoticeFocusRef.current = true
    else setNotice(undefined)
    navigate(memoryUrl({ view: 'people', person: id }))
  }

  const backToList = () => {
    setNotice(undefined)
    navigate(memoryUrl({ view: 'people', q: lastListQueryRef.current }))
  }

  // Merge a freshly reloaded person or commitment into current state immediately (used on CAS conflict reloads).
  const patchPersonInState = useCallback((fresh: PersonRecord) => {
    setPeopleState((cur) => cur.items
      ? { ...cur, items: cur.items.map((p) => p.id === fresh.id ? fresh : p) }
      : cur)
    setDetailState((cur) => cur.person && cur.person.id === fresh.id
      ? { ...cur, person: { ...cur.person, ...fresh } }
      : cur)
  }, [])

  const patchCommitmentInState = useCallback((fresh: CommitmentRecord) => {
    setCommitmentsState((cur) => cur.items
      ? { ...cur, items: cur.items.map((c) => c.id === fresh.id ? fresh : c) }
      : cur)
    setDetailCommitments((cur) => cur.items
      ? { ...cur, items: cur.items.map((c) => c.id === fresh.id ? fresh : c) }
      : cur)
    setDueActiveCommitments((cur) => fresh.status === 'active'
      ? cur.map((c) => c.id === fresh.id ? fresh : c)
      : cur.filter((c) => c.id !== fresh.id))
  }, [])

  const onCompleteCommitment = async (commitment: CommitmentRecord) => {
    if (completingId) return
    setCompletingId(commitment.id)
    setNotice(undefined)
    try {
      const completed = await completeCommitment(commitment.id, commitment.version)
      if (openCommitment?.id === commitment.id) setOpenCommitment(null)
      patchCommitmentInState(completed)
      setAnnouncement(`completed ${quoteShort(commitment.summary)}.`)
      setNotice({ tone: 'good', text: `completed ${quoteShort(commitment.summary)}.` })
      triggerRefresh()
    } catch (err) {
      const info = personalErrorText(err, 'could not complete this commitment.')
      if (info.conflict || info.invalidState) {
        try {
          const fresh = await readCommitment(commitment.id, new AbortController().signal)
          patchCommitmentInState(fresh)
          setNotice({
            tone: 'warn',
            text: fresh.status === 'active'
              ? `commitment changed (now v${fresh.version}). current state has been reloaded — try again.`
              : `commitment is already ${fresh.status} (v${fresh.version}). current state has been reloaded.`,
          })
        } catch {
          setNotice({ tone: 'warn', text: info.text })
        }
        triggerRefresh()
      } else if (info.notFound) {
        setNotice({ tone: 'warn', text: 'this commitment was already deleted. list refreshed.' })
        triggerRefresh()
      } else {
        setNotice({ tone: 'danger', text: info.text })
      }
    } finally {
      setCompletingId(null)
    }
  }

  const onToggleCommitmentMode = (scope: RowScope, id: string, mode: 'edit' | 'snooze' | null, returnFocusEl: HTMLButtonElement | null) => {
    setOpenCommitment(mode ? { scope, id, mode } : null)
    if (!mode && returnFocusEl?.isConnected) {
      requestAnimationFrame(() => returnFocusEl.focus({ preventScroll: true }))
    }
  }

  const onCommitmentSaved = (updated: CommitmentRecord, action: 'edit' | 'snooze' | 'recreate') => {
    setOpenCommitment(null)
    patchCommitmentInState(updated)
    const verb = action === 'recreate'
      ? `added commitment ${quoteShort(updated.summary)}.`
      : action === 'snooze'
        ? `snoozed ${quoteShort(updated.summary)}${updated.review_on ? ` (review ${updated.review_on})` : ''}.`
        : updated.status === 'canceled'
          ? `canceled ${quoteShort(updated.summary)}.`
          : `updated ${quoteShort(updated.summary)} (v${updated.version}).`
    setAnnouncement(verb)
    setNotice({ tone: 'good', text: verb })
    triggerRefresh()
  }

  const onDeletedPerson = (person: PersonRecord, result: PersonDeleteResult | null) => {
    setDeleting(undefined)
    const msg = result
      ? `deleted ${quoteShort(person.display_name)}${result.deleted_commitments > 0 ? ` and ${result.deleted_commitments} linked structured ${result.deleted_commitments === 1 ? 'commitment' : 'commitments'}` : ''}. ${result.retention_note}`
      : `${quoteShort(person.display_name)} was already deleted.`
    setAnnouncement(msg)
    setNotice({ tone: 'good', text: msg, savedGroup: 'people' })
    if (personId === person.id) {
      keepNoticeFocusRef.current = true
      navigate(memoryUrl({ view: 'people', q: lastListQueryRef.current }), { replace: true })
    }
    triggerRefresh()
  }

  const onDeletedCommitment = (commitment: CommitmentRecord, result: CommitmentDeleteResult | null) => {
    setDeleting(undefined)
    if (openCommitment?.id === commitment.id) setOpenCommitment(null)
    const msg = result
      ? `deleted commitment ${quoteShort(commitment.summary)}. ${result.retention_note}`
      : `commitment ${quoteShort(commitment.summary)} was already deleted.`
    setAnnouncement(msg)
    setNotice({ tone: 'good', text: msg, savedGroup: 'commitments' })
    triggerRefresh()
  }

  // Due-soon computation (filtered to urgent active commitments + upcoming birthdays + lapsed/soon cadences).
  const dueCommitments = useMemo(
    () => dueActiveCommitments.filter((c) => commitmentScheduleInfo(c).urgent),
    [dueActiveCommitments],
  )
  const duePeopleAlerts = useMemo(
    () => collectDueSoonPeople(peopleState.items ?? []),
    [peopleState.items],
  )
  const dueTotal = dueCommitments.length + duePeopleAlerts.length

  const statusBanner = notice && <div ref={noticeRef} tabIndex={-1}
    role={notice.tone === 'danger' ? 'alert' : 'status'}
    className={`flex min-h-target-pointer shrink-0 flex-wrap items-center justify-between gap-x-3 gap-y-1.5 border-b border-line-soft bg-stripe px-gutter py-2 font-mono text-xs outline-none focus:focus-indicator focus:-outline-offset-2 ${
      notice.tone === 'danger' ? 'text-danger' : notice.tone === 'warn' ? 'text-orange' : 'text-fg'
    }`}>
    <span className="min-w-0 flex-1 wrap-anywhere">{notice.text}</span>
    <span className="flex shrink-0 flex-wrap items-center gap-2">
      {notice.savedGroup && <Button className={peopleActionStyle}
        onClick={() => onOpenSavedGroup(notice.savedGroup!)}>
        review saved memory: {notice.savedGroup}
      </Button>}
      <Button className={`ghost ${peopleActionStyle}`} aria-label="dismiss notice"
        onClick={() => { setNotice(undefined); if (personId && detailHeadingRef.current) focusLanding(detailHeadingRef.current); else home() }}>
        dismiss
      </Button>
    </span>
  </div>

  let content: ReactNode
  if (personId) {
    const person = detailState.person
    const bday = person ? formatBirthday(person.birthday_month, person.birthday_day, person.birthday_year, true) : ''
    const bdaySoon = person ? birthdayUpcomingLabel(person.birthday_month, person.birthday_day) : null
    const cadence = person ? cadenceStatus(person.last_contact_at, person.contact_interval_days) : null

    content = <div className="grid min-w-0 gap-0 pb-8">
      <div className="flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-1.5 border-b border-line-strong bg-toolbar px-gutter py-2">
        <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1">
          <Button className={peopleActionStyle} onClick={backToList}>back to people</Button>
          <h2 id="agent-person-detail-title" ref={detailHeadingRef} tabIndex={-1}
            className="m-0 min-w-0 font-mono text-base/[22px] font-medium text-fg outline-none wrap-anywhere focus-visible:focus-indicator">
            {person ? person.display_name : 'person record'}
          </h2>
          {person && <span className="font-mono text-2xs text-muted tabular-nums">v{person.version}</span>}
        </div>
        <div className="flex shrink-0 flex-wrap items-center gap-2">
          <Button className={peopleActionStyle} disabled={detailState.loading} onClick={triggerRefresh}>refresh</Button>
        </div>
      </div>

      <StoreSeparationBar compact onOpenSavedGroup={onOpenSavedGroup} />
      {statusBanner}

      {detailState.notFound ? <StateMessage role="alert"
        message="this person record was not found. it may have been deleted."
        action={<Button className={peopleActionStyle} onClick={backToList}>back to people</Button>} />
        : detailState.error && !person ? <StateMessage role="alert" message={detailState.error}
          action={<Button className={peopleActionStyle} onClick={triggerRefresh}>retry</Button>} />
        : !person ? <StateMessage message="loading person record…" />
        : <>
          {detailState.error && <StaleBanner what="person record" detail={detailState.error} onRetry={triggerRefresh} />}

          <div className={`grid min-w-0 gap-3 px-gutter py-3${detailState.loading ? ' opacity-60' : ''}`}>
            <div className="flex min-w-0 flex-wrap items-center gap-2">
              {bdaySoon && <StatusBadge tone="warn">{bdaySoon}</StatusBadge>}
              {cadence?.urgent && <StatusBadge tone={cadence.state === 'lapsed' ? 'warn' : 'neutral'}>{cadence.label}</StatusBadge>}
              <StatusBadge tone="neutral">
                {person.active_commitments} active {person.active_commitments === 1 ? 'commitment' : 'commitments'}
              </StatusBadge>
            </div>

            <Facts className="my-0!" rows={[
              ['aliases', person.aliases.length > 0 ? person.aliases.join(', ') : 'none'],
              ['birthday', bday
                ? <>{bday}{person.birthday_month === 2 && person.birthday_day === 29 && <span className="text-muted"> (mar 1 in non-leap years)</span>}</>
                : 'not set'],
              ['last contact', person.last_contact_at
                ? <>{formatTimestampDate(person.last_contact_at)}{person.last_contact_source ? ` · source: ${sourceChannelLabel(person.last_contact_source)}` : ''}</>
                : 'not recorded'],
              ['contact cadence', cadence?.detail ?? 'off (opt-in)'],
              ['updated', <><Ago iso={person.updated_at} /> · created <Ago iso={person.created_at} /></>],
            ]} />

            <div className="flex min-w-0 flex-wrap items-center gap-2 pt-1">
              <Button ref={editPersonBtnRef} className={peopleActionStyle}
                aria-expanded={editingPerson}
                onClick={() => { setEditingPerson((open) => !open); setCreatingCommitment(false) }}>
                {editingPerson ? 'close edit' : 'edit person'}
              </Button>
              <Button ref={addCommitmentBtnRef} className={`primary ${peopleActionStyle}`}
                aria-expanded={creatingCommitment}
                onClick={() => { setCreatingCommitment((open) => !open); setEditingPerson(false) }}>
                {creatingCommitment ? 'close new commitment' : 'add commitment'}
              </Button>
              <Button className={`danger ${peopleActionStyle}`} aria-haspopup="dialog"
                aria-label={`delete ${quoteShort(person.display_name)}`}
                onClick={(event) => openDialog(event, () => setDeleting({
                  kind: 'person',
                  person,
                  totalCommitments: detailStatus === 'all' ? detailCommitments.total : undefined,
                }))}>
                delete person
              </Button>
            </div>

            {editingPerson && <PersonForm mode="edit" person={person}
              onSaved={(updated, created) => {
                setEditingPerson(false)
                if (created) {
                  const msg = `added ${quoteShort(updated.display_name)} as a new person.`
                  setAnnouncement(msg)
                  setNotice({ tone: 'good', text: msg })
                  triggerRefresh()
                  openPerson(updated.id, true)
                  return
                }
                patchPersonInState(updated)
                const msg = `updated ${quoteShort(updated.display_name)} (v${updated.version}).`
                setAnnouncement(msg)
                setNotice({ tone: 'good', text: msg })
                triggerRefresh()
                requestAnimationFrame(() => editPersonBtnRef.current?.focus({ preventScroll: true }))
              }}
              onReloaded={(fresh) => patchPersonInState(fresh)}
              onCancel={() => {
                setEditingPerson(false)
                requestAnimationFrame(() => editPersonBtnRef.current?.focus({ preventScroll: true }))
              }} />}

            {creatingCommitment && <CommitmentForm mode="create" personId={person.id} personName={person.display_name}
              onSaved={(created) => {
                setCreatingCommitment(false)
                const msg = `added commitment ${quoteShort(created.summary)}.`
                setAnnouncement(msg)
                setNotice({ tone: 'good', text: msg })
                triggerRefresh()
                requestAnimationFrame(() => addCommitmentBtnRef.current?.focus({ preventScroll: true }))
              }}
              onCancel={() => {
                setCreatingCommitment(false)
                requestAnimationFrame(() => addCommitmentBtnRef.current?.focus({ preventScroll: true }))
              }} />}
          </div>

          <section aria-labelledby={detailCommitmentsHeadingId} className="min-w-0">
            <div className={sectionHeaderStyle}>
              <h3 id={detailCommitmentsHeadingId} className="m-0 font-mono text-sm font-medium text-fg">
                commitments {detailCommitments.items !== null && <span className="font-normal text-muted tabular-nums">{detailCommitments.total}</span>}
              </h3>
              <div className="flex min-w-0 flex-wrap items-center gap-1" role="group" aria-label="filter person commitments">
                {(['active', 'completed', 'canceled', 'all'] as const).map((status) => (
                  <Button key={status} className={filterButtonStyle} aria-pressed={detailStatus === status}
                    onClick={() => setDetailStatus(status)}>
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

            {detailCommitments.error && !detailCommitments.items
              ? <StateMessage role="alert" message={detailCommitments.error}
                action={<Button className={peopleActionStyle} onClick={triggerRefresh}>retry</Button>} />
              : detailCommitments.items === null ? <StateMessage message="loading commitments…" />
              : <>
                {detailCommitments.error && <StaleBanner what="commitments" detail={detailCommitments.error} onRetry={triggerRefresh} />}
                {detailCommitments.items.length === 0
                  ? <StateMessage message={detailStatus === 'active'
                    ? `no active commitments for ${person.display_name}.`
                    : `no ${detailStatus} commitments for ${person.display_name}.`}
                    action={detailStatus === 'active'
                      ? <Button className={`primary ${peopleActionStyle}`} onClick={() => setCreatingCommitment(true)}>add commitment</Button>
                      : <Button className={peopleActionStyle} onClick={() => setDetailStatus('active')}>show active</Button>} />
                  : <ul className={`m-0 list-none p-0${detailCommitments.loading ? ' opacity-60' : ''}`}>
                    {detailCommitments.items.map((commitment) => <CommitmentRow key={commitment.id}
                      commitment={commitment}
                      scope="detail"
                      showPersonLink={false}
                      busyComplete={completingId === commitment.id}
                      openMode={openCommitment?.scope === 'detail' && openCommitment.id === commitment.id ? openCommitment.mode : null}
                      onOpenPerson={openPerson}
                      onComplete={(item) => void onCompleteCommitment(item)}
                      onToggleMode={onToggleCommitmentMode}
                      onSaved={onCommitmentSaved}
                      onReloaded={patchCommitmentInState}
                      onRequestDelete={(target) => setDeleting(target)}
                      registerRow={registerCommitmentRow} />)}
                  </ul>}
                {detailCommitments.nextOffset !== null && <div className="flex flex-wrap items-center gap-2 px-gutter py-3">
                  <Button className={peopleActionStyle} busy={detailCommitments.loadingMore}
                    failed={!!detailCommitments.loadMoreError}
                    onClick={() => void loadMoreDetailCommitments()}>
                    {detailCommitments.loadingMore ? 'loading more…' : `load more commitments (${detailCommitments.items.length} of ${detailCommitments.total})`}
                  </Button>
                  {detailCommitments.loadMoreError && <span role="alert" className="font-mono text-xs text-danger wrap-anywhere">{detailCommitments.loadMoreError}</span>}
                </div>}
              </>}
          </section>
        </>}
    </div>
  } else {
    const trimmed = searchText.trim()
    content = <div className="grid min-w-0 gap-0 pb-8">
      <StoreSeparationBar onOpenSavedGroup={onOpenSavedGroup} />

      <div className="flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-2 border-b border-line-soft bg-canvas px-gutter py-2">
        <div className="flex min-w-0 flex-1 flex-wrap items-center gap-2">
          <div className="min-w-0 w-72 max-w-full max-[700px]:w-full [&_.search-field]:w-full">
            <SearchField label="search people by name or alias" placeholder="search name or alias"
              value={searchText} onChange={(val) => setSearchText(val.slice(0, MAX_SEARCH_CHARS))} />
          </div>
          {peopleState.items !== null && <span role="status" aria-live="polite"
            className="font-mono text-xs text-muted tabular-nums whitespace-nowrap">
            {committedQuery
              ? `${peopleState.total} matching ${peopleState.total === 1 ? 'person' : 'people'}`
              : `${peopleState.total} ${peopleState.total === 1 ? 'person' : 'people'}`}
          </span>}
        </div>
        <div className="flex shrink-0 flex-wrap items-center gap-2">
          <Button ref={addPersonBtnRef} className={`primary ${peopleActionStyle}`}
            aria-expanded={creatingPerson}
            onClick={() => setCreatingPerson((open) => !open)}>
            {creatingPerson ? 'close form' : 'add person'}
          </Button>
          <Button className={peopleActionStyle} disabled={peopleState.loading && commitmentsState.loading} onClick={triggerRefresh}>
            refresh
          </Button>
        </div>
      </div>

      {statusBanner}

      {creatingPerson && <div className="border-b border-line-strong bg-canvas px-gutter py-3">
        <PersonForm mode="create"
          onSaved={(created) => {
            setCreatingPerson(false)
            const msg = `added ${quoteShort(created.display_name)}.`
            setAnnouncement(msg)
            setNotice({ tone: 'good', text: msg })
            triggerRefresh()
            openPerson(created.id, true)
          }}
          onCancel={() => {
            setCreatingPerson(false)
            requestAnimationFrame(() => addPersonBtnRef.current?.focus({ preventScroll: true }))
          }} />
      </div>}

      {!committedQuery && dueTotal > 0 && <section aria-labelledby={dueHeadingId} className="min-w-0">
        <div className={sectionHeaderStyle}>
          <h2 id={dueHeadingId} className="m-0 font-mono text-sm font-medium text-fg">
            due soon <span className="font-normal text-muted tabular-nums">{dueTotal}</span>
          </h2>
          <span className="min-w-0 font-mono text-xs text-muted wrap-anywhere">
            upcoming deadlines, reviews, birthdays within 14 days, and opted-in check-ins.
          </span>
        </div>
        {duePeopleAlerts.length > 0 && <ul className="m-0 list-none p-0">
          {duePeopleAlerts.map((alert) => <li key={`${alert.kind}:${alert.person.id}`} className="min-w-0">
            <Link to={memoryUrl({ view: 'people', person: alert.person.id })}
              className={rowLinkStyle}
              onClick={(event) => {
                if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) return
                event.preventDefault()
                openPerson(alert.person.id)
              }}>
              <span className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
                <StatusBadge tone={alert.tone}>{alert.label}</StatusBadge>
                <span className="font-mono text-sm font-medium text-fg wrap-anywhere">{alert.person.display_name}</span>
                {alert.person.aliases.length > 0 && <span className="font-mono text-2xs text-muted wrap-anywhere">
                  ({alert.person.aliases[0]})
                </span>}
              </span>
            </Link>
          </li>)}
        </ul>}
        {dueCommitments.length > 0 && <ul className="m-0 list-none p-0">
          {dueCommitments.map((commitment) => <CommitmentRow key={`due:${commitment.id}`}
            commitment={commitment}
            scope="due"
            showPersonLink
            busyComplete={completingId === commitment.id}
            openMode={openCommitment?.scope === 'due' && openCommitment.id === commitment.id ? openCommitment.mode : null}
            onOpenPerson={openPerson}
            onComplete={(item) => void onCompleteCommitment(item)}
            onToggleMode={onToggleCommitmentMode}
            onSaved={onCommitmentSaved}
            onReloaded={patchCommitmentInState}
            onRequestDelete={(target) => setDeleting(target)} />)}
        </ul>}
      </section>}

      <section aria-labelledby={peopleHeadingId} className="min-w-0">
        <div className={sectionHeaderStyle}>
          <h2 id={peopleHeadingId} className="m-0 font-mono text-sm font-medium text-fg">
            people {peopleState.items !== null && <span className="font-normal text-muted tabular-nums">{peopleState.total}</span>}
          </h2>
          <span className="min-w-0 font-mono text-xs text-muted wrap-anywhere max-[700px]:hidden">
            select a person to edit dates, cadence, and commitments.
          </span>
        </div>

        {peopleState.error && !peopleState.items ? <StateMessage role="alert"
          message={peopleState.error}
          action={committedQuery
            ? <Button className={peopleActionStyle} onClick={clearSearch}>clear search</Button>
            : <Button className={peopleActionStyle} onClick={triggerRefresh}>retry</Button>} />
          : peopleState.items === null ? <StateMessage message="loading people…" />
          : <>
            {peopleState.error && <StaleBanner what="people" detail={peopleState.error} onRetry={triggerRefresh} />}
            {peopleState.items.length === 0 ? <StateMessage
              message={trimmed
                ? `no people match “${trimmed}”.`
                : 'no structured people records yet. add a person here or mention someone explicitly in a turn.'}
              action={trimmed
                ? <Button className={peopleActionStyle} onClick={clearSearch}>clear search</Button>
                : <Button className={`primary ${peopleActionStyle}`} onClick={() => setCreatingPerson(true)}>add person</Button>} />
              : <ul className={`m-0 list-none p-0${peopleState.loading ? ' opacity-60' : ''}`}>
                {peopleState.items.map((person) => <PersonRow key={person.id} person={person}
                  onOpen={openPerson} registerLink={registerPersonLink} />)}
              </ul>}
            {peopleState.nextOffset !== null && <div className="flex flex-wrap items-center gap-2 px-gutter py-3">
              <Button className={peopleActionStyle} busy={peopleState.loadingMore}
                failed={!!peopleState.loadMoreError}
                onClick={() => void loadMorePeople()}>
                {peopleState.loadingMore ? 'loading more…' : `load more people (${peopleState.items.length} of ${peopleState.total})`}
              </Button>
              {peopleState.loadMoreError && <span role="alert" className="font-mono text-xs text-danger wrap-anywhere">{peopleState.loadMoreError}</span>}
            </div>}
          </>}
      </section>

      <section aria-labelledby={commitmentsHeadingId} className="min-w-0">
        <div className={sectionHeaderStyle}>
          <h2 id={commitmentsHeadingId} className="m-0 font-mono text-sm font-medium text-fg">
            commitments {commitmentsState.items !== null && <span className="font-normal text-muted tabular-nums">{commitmentsState.total}</span>}
          </h2>
          <div className="flex min-w-0 flex-wrap items-center gap-1" role="group" aria-label="commitment status">
            {(['active', 'completed', 'canceled', 'all'] as const).map((status) => (
              <Button key={status} className={filterButtonStyle} aria-pressed={commitmentStatus === status}
                onClick={() => setCommitmentStatus(status)}>
                {status}
              </Button>
            ))}
          </div>
          <div className="flex min-w-0 flex-wrap items-center gap-1" role="group" aria-label="commitment direction">
            {([['all', 'both directions'], ['operator_to_person', 'i promised'], ['person_to_operator', 'they promised']] as const).map(([dir, text]) => (
              <Button key={dir} className={filterButtonStyle} aria-pressed={commitmentDirection === dir}
                onClick={() => setCommitmentDirection(dir)}>
                {text}
              </Button>
            ))}
          </div>
        </div>

        {commitmentsState.error && !commitmentsState.items
          ? <StateMessage role="alert" message={commitmentsState.error}
            action={<Button className={peopleActionStyle} onClick={triggerRefresh}>retry</Button>} />
          : commitmentsState.items === null ? <StateMessage message="loading commitments…" />
          : <>
            {commitmentsState.error && <StaleBanner what="commitments" detail={commitmentsState.error} onRetry={triggerRefresh} />}
            {commitmentsState.items.length === 0
              ? <StateMessage message={commitmentStatus === 'active' && commitmentDirection === 'all'
                ? 'no active commitments.'
                : 'no commitments match this filter.'}
                action={commitmentStatus !== 'active' || commitmentDirection !== 'all'
                  ? <Button className={peopleActionStyle} onClick={() => { setCommitmentStatus('active'); setCommitmentDirection('all') }}>show active</Button>
                  : undefined} />
              : <ul className={`m-0 list-none p-0${commitmentsState.loading ? ' opacity-60' : ''}`}>
                {commitmentsState.items.map((commitment) => <CommitmentRow key={commitment.id}
                  commitment={commitment}
                  scope="list"
                  showPersonLink
                  busyComplete={completingId === commitment.id}
                  openMode={openCommitment?.scope === 'list' && openCommitment.id === commitment.id ? openCommitment.mode : null}
                  onOpenPerson={openPerson}
                  onComplete={(item) => void onCompleteCommitment(item)}
                  onToggleMode={onToggleCommitmentMode}
                  onSaved={onCommitmentSaved}
                  onReloaded={patchCommitmentInState}
                  onRequestDelete={(target) => setDeleting(target)}
                  registerRow={registerCommitmentRow} />)}
              </ul>}
            {commitmentsState.nextOffset !== null && <div className="flex flex-wrap items-center gap-2 px-gutter py-3">
              <Button className={peopleActionStyle} busy={commitmentsState.loadingMore}
                failed={!!commitmentsState.loadMoreError}
                onClick={() => void loadMoreCommitments()}>
                {commitmentsState.loadingMore ? 'loading more…' : `load more commitments (${commitmentsState.items.length} of ${commitmentsState.total})`}
              </Button>
              {commitmentsState.loadMoreError && <span role="alert" className="font-mono text-xs text-danger wrap-anywhere">{commitmentsState.loadMoreError}</span>}
            </div>}
          </>}
      </section>

      {peopleState.items !== null && peopleState.total > 0 && peopleState.items.length === peopleState.total && dueTotal === 0 && !committedQuery && (
        <Note className="mx-gutter! my-3! max-w-none! text-xs!">
          nothing due soon across {peopleState.total} {peopleState.total === 1 ? 'person' : 'people'} and {dueActiveCommitments.length} active {dueActiveCommitments.length === 1 ? 'commitment' : 'commitments'}.
        </Note>
      )}
    </div>
  }

  return <>
    <p className="sr-only" role="status" aria-live="polite" aria-atomic="true">{announcement}</p>
    {content}
    <DeleteRetentionDialog target={deleting}
      onClose={() => setDeleting(undefined)}
      onDeletedPerson={onDeletedPerson}
      onDeletedCommitment={onDeletedCommitment}
      onReloadedPerson={patchPersonInState}
      onReloadedCommitment={patchCommitmentInState}
      onOpenSavedGroup={onOpenSavedGroup} />
  </>
}
