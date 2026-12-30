// NM-267 S4: structured people and commitments review inside /agent?memory&view=people.
// Thin coordinator over PeopleOverview and PersonDetail; owns URL routing, shared status notices,
// and the retention-disclosing delete dialog. Never merges or silently overwrites zeta saved memory.
import { useCallback, useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router'
import { Button, focusLanding } from '../ui'
import { useOwnedWrite } from './agentOutage'
import { useUrlParams } from '../urlParams'
import {
  type CommitmentDeleteResult,
  type CommitmentRecord,
  type PersonDeleteResult,
  type PersonRecord,
} from './agentMainApi'
import { memoryUrl } from './agentPeopleLogic'
import { type DeleteRecordTarget, DeleteRetentionDialog, peopleActionStyle } from './AgentPeopleForms'
import { PeopleOverview } from './AgentPeopleOverview'
import { PersonDetail } from './AgentPersonDetail'
import { type NoticeBanner, type PatchRegistry, quoteShort } from './AgentPeopleShared'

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

  const [refreshTick, setRefreshTick] = useState(0)
  const [deleting, setDeleting] = useState<DeleteRecordTarget | undefined>()
  const [notice, setNotice] = useState<NoticeBanner | undefined>()
  const [announcement, setAnnouncement] = useState('')
  const [hostToday, setHostToday] = useState<string | undefined>()
  const [returnFocusPersonId, setReturnFocusPersonId] = useState<string | null>(null)
  const [suppressDetailHeadingFocus, setSuppressDetailHeadingFocus] = useState(false)

  const noticeRef = useRef<HTMLDivElement>(null)
  const lastListQueryRef = useRef(urlQuery.trim())
  const prevPersonIdRef = useRef<string | null>(personId)
  const keepNoticeFocusRef = useRef(false)
  const patchRef = useRef<PatchRegistry>({})

  const triggerRefresh = useCallback(() => setRefreshTick((n) => n + 1), [])

  useEffect(() => {
    if (!personId) lastListQueryRef.current = urlQuery.trim()
  }, [personId, urlQuery])

  useEffect(() => {
    if (notice) noticeRef.current?.focus({ preventScroll: true })
  }, [notice])

  // Manage return-focus target across list <-> detail navigation (including browser Back/Forward).
  useEffect(() => {
    const prev = prevPersonIdRef.current
    prevPersonIdRef.current = personId
    if (personId && personId !== prev) {
      const keepNotice = keepNoticeFocusRef.current
      keepNoticeFocusRef.current = false
      setSuppressDetailHeadingFocus(keepNotice)
      setReturnFocusPersonId(null)
    } else if (!personId && prev) {
      const keepNotice = keepNoticeFocusRef.current
      keepNoticeFocusRef.current = false
      setSuppressDetailHeadingFocus(false)
      if (!keepNotice) setReturnFocusPersonId(prev)
    }
  }, [personId])

  const syncQuery = useCallback((trimmed: string) => {
    lastListQueryRef.current = trimmed
    if (trimmed !== urlQuery.trim()) {
      navigate(memoryUrl({ view: 'people', q: trimmed }), { replace: true })
    }
  }, [urlQuery, navigate])

  const openPerson = useCallback((id: string, keepNotice = false) => {
    if (keepNotice) keepNoticeFocusRef.current = true
    else setNotice(undefined)
    navigate(memoryUrl({ view: 'people', person: id }))
  }, [navigate])

  const backToList = useCallback(() => {
    setNotice(undefined)
    navigate(memoryUrl({ view: 'people', q: lastListQueryRef.current }))
  }, [navigate])

  const clearReturnFocus = useCallback(() => setReturnFocusPersonId(null), [])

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
    const msg = result
      ? `deleted commitment ${quoteShort(commitment.summary)}. ${result.retention_note}`
      : `commitment ${quoteShort(commitment.summary)} was already deleted.`
    setAnnouncement(msg)
    setNotice({ tone: 'good', text: msg, savedGroup: 'commitments' })
    triggerRefresh()
  }

  // A refused or unconfirmed write goes to the surface's alert; the banner keeps it as plain text.
  useOwnedWrite(() => false, { outcome: notice?.tone === 'danger' && notice.text })
  const statusBanner = notice && <div ref={noticeRef} tabIndex={-1}
    role={notice.tone === 'danger' ? undefined : 'status'}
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
        onClick={() => {
          setNotice(undefined)
          const detailHeading = personId ? document.getElementById('agent-person-detail-title') : null
          if (detailHeading) focusLanding(detailHeading)
          else home()
        }}>
        dismiss
      </Button>
    </span>
  </div>

  return <>
    <p className="sr-only" role="status" aria-live="polite" aria-atomic="true">{announcement}</p>
    {personId
      ? <PersonDetail key={personId}
        personId={personId}
        refreshTick={refreshTick}
        statusBanner={statusBanner}
        suppressHeadingFocus={suppressDetailHeadingFocus}
        patchRef={patchRef}
        onBack={backToList}
        onOpenPerson={openPerson}
        onOpenSavedGroup={onOpenSavedGroup}
        onRequestDelete={setDeleting}
        onNotice={setNotice}
        onAnnounce={setAnnouncement}
        onRefresh={triggerRefresh}
        onBusyChange={onBusyChange}
        onHostToday={setHostToday} />
      : <PeopleOverview
        urlQuery={urlQuery}
        refreshTick={refreshTick}
        statusBanner={statusBanner}
        returnFocusPersonId={returnFocusPersonId}
        patchRef={patchRef}
        onSyncQuery={syncQuery}
        onOpenPerson={openPerson}
        onOpenSavedGroup={onOpenSavedGroup}
        onRequestDelete={setDeleting}
        onNotice={setNotice}
        onAnnounce={setAnnouncement}
        onRefresh={triggerRefresh}
        onBusyChange={onBusyChange}
        onHostToday={setHostToday}
        onReturnFocusHandled={clearReturnFocus}
        home={home} />}
    <DeleteRetentionDialog target={deleting}
      hostToday={hostToday}
      onClose={() => setDeleting(undefined)}
      onDeletedPerson={onDeletedPerson}
      onDeletedCommitment={onDeletedCommitment}
      onReloadedPerson={(fresh) => patchRef.current.person?.(fresh)}
      onReloadedCommitment={(fresh) => patchRef.current.commitment?.(fresh)}
      onOpenSavedGroup={onOpenSavedGroup} />
  </>
}
