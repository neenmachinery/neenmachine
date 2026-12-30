import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { holdFocusForWrite } from '../../formWrite'
import {
  DocumentsApiError,
  getDocument,
  isNotReadyError,
  isVersionConflictError,
  patchDocument,
  purgeDocument,
  reprocessDocument,
  restoreDocument,
  trashDocument,
} from '../documentsApi'
import {
  type ConfirmableField,
  type DocumentDetail,
  type DocumentEditDraft,
  type DocumentSummary,
  type PurgeReceipt,
  buildCorrectionPatch,
  describeConflictChanges,
  draftFromDetail,
  hasDraftEdits,
  isDraftDirty,
  purgeConfirmationToken,
} from '../documentsTypes'

export type ConflictState = {
  previous: DocumentDetail
  latest: DocumentDetail
  changedFields: string[]
}

export type StoredDocumentDraft = {
  baseDetail: DocumentDetail
  draft: DocumentEditDraft
  conflict: ConflictState | null
}

export type DocumentDraftStore = {
  get: (docId: string) => StoredDocumentDraft | undefined
  set: (docId: string, entry: StoredDocumentDraft) => void
  clear: (docId: string) => void
  clearAll: () => void
}

type LocalDraftEntry = StoredDocumentDraft & { docId: string }

export type DocumentAction = 'reprocess' | 'trash' | 'restore' | 'confirm'

// A failed action, shown by the control that triggered it. `retry` names what its Retry repeats: the action on the
// current version (after a version conflict reloaded it), or only the read when that reload failed.
export type ActionProblem = { action: DocumentAction; message: string; retry: 'action' | 'read' | null }

// Whether a lifecycle action still applies to this version of the document.
function actionApplies(action: DocumentAction, detail: DocumentDetail): boolean {
  if (action === 'restore') return detail.deleted_at !== null
  if (action === 'reprocess') return detail.deleted_at === null && detail.state !== 'processing'
  return detail.deleted_at === null
}

/**
 * In-memory per-document draft store scoped to the documents view lifecycle.
 * Preserves unsaved edits and conflict states across selection, filter, and back navigation
 * without writing any document data to browser persistent storage.
 */
export function useDocumentDraftStore(): DocumentDraftStore {
  const entriesRef = useRef<Map<string, StoredDocumentDraft>>(new Map())

  const get = useCallback((docId: string) => entriesRef.current.get(docId), [])
  const set = useCallback((docId: string, entry: StoredDocumentDraft) => {
    entriesRef.current.set(docId, entry)
  }, [])
  const clear = useCallback((docId: string) => {
    entriesRef.current.delete(docId)
  }, [])
  const clearAll = useCallback(() => {
    entriesRef.current.clear()
  }, [])

  return useMemo(() => ({ get, set, clear, clearAll }), [get, set, clear, clearAll])
}

export function useDocumentDraft({
  docId,
  draftStore,
  onChanged,
  onTrashed,
  onRestored,
  onPurged,
  onVaultNotReady,
  onConflict,
}: {
  docId: string
  draftStore: DocumentDraftStore
  onChanged: () => void
  onTrashed: (summary: DocumentSummary) => void
  onRestored: (summary: DocumentSummary) => void
  onPurged: (receipt: PurgeReceipt) => void
  onVaultNotReady: (error: DocumentsApiError) => void
  // A draft conflict (or its failed reload) needs Edit in view.
  onConflict?: () => void
}) {
  const queryClient = useQueryClient()
  const mountedRef = useRef(true)
  const activeDocIdRef = useRef(docId)
  activeDocIdRef.current = docId

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])

  const detailQuery = useQuery({
    queryKey: ['documents', 'detail', docId],
    queryFn: ({ signal }) => getDocument(docId, signal),
    gcTime: 0,
    retry: false,
    refetchInterval: (query) => (query.state.data?.state === 'processing' ? 2500 : false),
  })

  const detail = detailQuery.data ?? null

  const [draftEntry, setDraftEntry] = useState<LocalDraftEntry | null>(() => {
    const stored = draftStore.get(docId)
    return stored ? { docId, ...stored } : null
  })
  const [saving, setSaving] = useState(false)
  const [formError, setFormError] = useState<string | null>(null)
  const [actionBusy, setActionBusy] = useState<DocumentAction | null>(null)
  const [actionProblem, setActionProblem] = useState<ActionProblem | null>(null)
  const [purgeBusy, setPurgeBusy] = useState(false)
  const [purgeError, setPurgeError] = useState<string | null>(null)

  const currentEntry = draftEntry && draftEntry.docId === docId ? draftEntry : null
  const activeEntry: LocalDraftEntry | null =
    currentEntry ??
    (detail && detail.id === docId
      ? { docId, baseDetail: detail, draft: draftFromDetail(detail), conflict: null }
      : null)

  // Surface vault not-ready errors from detail fetch.
  useEffect(() => {
    if (detailQuery.error && isNotReadyError(detailQuery.error)) {
      onVaultNotReady(detailQuery.error)
    }
  }, [detailQuery.error, onVaultNotReady])

  // Notify list when a processing document finishes in the background.
  const prevStateRef = useRef<{ docId: string; state: string } | null>(null)
  useEffect(() => {
    if (!detail || detail.id !== docId) return
    if (
      prevStateRef.current?.docId === docId &&
      prevStateRef.current.state === 'processing' &&
      detail.state !== 'processing'
    ) {
      onChanged()
    }
    prevStateRef.current = { docId, state: detail.state }
  }, [docId, detail?.state, onChanged])

  // Reinitialize local state if docId changes on the same mounted hook instance.
  useEffect(() => {
    const stored = draftStore.get(docId)
    setDraftEntry(stored ? { docId, ...stored } : null)
    setFormError(null)
    setActionProblem(null)
    setPurgeError(null)
    setSaving(false)
    setActionBusy(null)
    setPurgeBusy(false)
  }, [docId, draftStore])

  // Synchronize clean drafts with newer server details while keeping dirty/conflicted drafts
  // pinned to their explicit baseDetail and version for compare-and-set.
  useEffect(() => {
    if (!detail || detail.id !== docId) return
    if (!currentEntry) {
      const stored = draftStore.get(docId)
      if (stored) {
        setDraftEntry({ docId, ...stored })
      } else {
        setDraftEntry({ docId, baseDetail: detail, draft: draftFromDetail(detail), conflict: null })
      }
      return
    }
    if (currentEntry.conflict) return
    if (
      detail.version !== currentEntry.baseDetail.version &&
      !hasDraftEdits(currentEntry.baseDetail, currentEntry.draft)
    ) {
      draftStore.clear(docId)
      setDraftEntry({ docId, baseDetail: detail, draft: draftFromDetail(detail), conflict: null })
    }
  }, [docId, detail, currentEntry, draftStore])

  const updateDraft = useCallback(
    (updater: (current: DocumentEditDraft) => DocumentEditDraft) => {
      if (!activeEntry) return
      const nextDraft = updater(activeEntry.draft)
      const keepStored = hasDraftEdits(activeEntry.baseDetail, nextDraft) || activeEntry.conflict !== null
      if (keepStored) {
        const stored: StoredDocumentDraft = {
          baseDetail: activeEntry.baseDetail,
          draft: nextDraft,
          conflict: activeEntry.conflict,
        }
        draftStore.set(docId, stored)
        setDraftEntry({ docId, ...stored })
      } else {
        draftStore.clear(docId)
        const syncTarget = detail && detail.id === docId ? detail : activeEntry.baseDetail
        setDraftEntry({
          docId,
          baseDetail: syncTarget,
          draft: syncTarget.version !== activeEntry.baseDetail.version ? draftFromDetail(syncTarget) : nextDraft,
          conflict: null,
        })
      }
      setFormError(null)
    },
    [activeEntry, detail, docId, draftStore],
  )

  const resetDraftTo = useCallback(
    (target: DocumentDetail) => {
      draftStore.clear(docId)
      setDraftEntry({ docId, baseDetail: target, draft: draftFromDetail(target), conflict: null })
      setFormError(null)
    },
    [docId, draftStore],
  )

  const reloadAfterConflict = useCallback(
    async (
      previous: DocumentDetail,
      preservedDraft: DocumentEditDraft | null,
      preservedBase: DocumentDetail,
    ): Promise<DocumentDetail | null> => {
      const requestDocId = docId
      try {
        const latest = await getDocument(requestDocId)
        queryClient.setQueryData(['documents', 'detail', requestDocId], latest)
        const changedFields = describeConflictChanges(previous, latest)
        const nextConflict: ConflictState = { previous, latest, changedFields }
        const draftToKeep = preservedDraft ?? draftFromDetail(latest)
        const stored: StoredDocumentDraft = {
          baseDetail: preservedBase,
          draft: draftToKeep,
          conflict: nextConflict,
        }
        draftStore.set(requestDocId, stored)
        if (mountedRef.current && activeDocIdRef.current === requestDocId) {
          setDraftEntry({ docId: requestDocId, ...stored })
          setFormError(null)
          queueMicrotask(() => onConflict?.())
        }
        onChanged()
        return latest
      } catch (error) {
        if (isNotReadyError(error)) onVaultNotReady(error)
        if (mountedRef.current && activeDocIdRef.current === requestDocId) {
          setFormError('This document changed on the server and could not be reloaded. Retry shortly.')
          queueMicrotask(() => onConflict?.())
        }
        return null
      }
    },
    [docId, draftStore, onChanged, onConflict, onVaultNotReady, queryClient],
  )

  const saveDraft = useCallback(
    async (options?: { targetOverride?: DocumentDetail; formElement?: HTMLFormElement | null }) => {
      if (!activeEntry || saving) return
      const requestDocId = docId
      const targetDetail = options?.targetOverride ?? (activeEntry.conflict ? activeEntry.conflict.latest : activeEntry.baseDetail)
      const currentDraft = activeEntry.draft
      const built = buildCorrectionPatch(targetDetail, currentDraft)
      if (built.error) {
        setFormError(built.error)
        return
      }
      if (!built.patch) {
        if (activeEntry.conflict) {
          draftStore.clear(requestDocId)
          setDraftEntry({
            docId: requestDocId,
            baseDetail: targetDetail,
            draft: draftFromDetail(targetDetail),
            conflict: null,
          })
          setFormError(null)
        } else {
          setFormError('Make a change or confirm a field before saving.')
        }
        return
      }

      holdFocusForWrite(options?.formElement ?? null)
      setSaving(true)
      setFormError(null)
      setActionProblem(null)
      try {
        const updated = await patchDocument(targetDetail.id, targetDetail.version, built.patch)
        queryClient.setQueryData(['documents', 'detail', requestDocId], updated)
        draftStore.clear(requestDocId)
        if (mountedRef.current && activeDocIdRef.current === requestDocId) {
          setDraftEntry({
            docId: requestDocId,
            baseDetail: updated,
            draft: draftFromDetail(updated),
            conflict: null,
          })
        }
        onChanged()
      } catch (error) {
        if (isNotReadyError(error)) onVaultNotReady(error)
        if (isVersionConflictError(error)) {
          await reloadAfterConflict(targetDetail, currentDraft, activeEntry.baseDetail)
          return
        }
        if (mountedRef.current && activeDocIdRef.current === requestDocId) {
          setFormError(error instanceof DocumentsApiError ? error.message : 'Could not save document changes.')
        }
      } finally {
        if (mountedRef.current && activeDocIdRef.current === requestDocId) {
          setSaving(false)
        }
      }
    },
    [activeEntry, docId, draftStore, onChanged, onVaultNotReady, queryClient, reloadAfterConflict, saving],
  )

  const quickConfirm = useCallback(
    async (fields: ConfirmableField[]) => {
      if (!detail || !activeEntry || detail.deleted_at || actionBusy || saving || fields.length === 0) return
      const requestDocId = docId
      const targetDetail = activeEntry.conflict ? activeEntry.conflict.latest : activeEntry.baseDetail
      const currentDraft = activeEntry.draft
      const hadUnsavedEdits = hasDraftEdits(activeEntry.baseDetail, currentDraft)

      setActionBusy('confirm')
      setActionProblem(null)
      setFormError(null)
      const confirmations: Partial<Record<ConfirmableField, boolean>> = {}
      for (const field of fields) confirmations[field] = true
      try {
        const updated = await patchDocument(targetDetail.id, targetDetail.version, { confirmations })
        queryClient.setQueryData(['documents', 'detail', requestDocId], updated)
        if (!hadUnsavedEdits) {
          draftStore.clear(requestDocId)
          if (mountedRef.current && activeDocIdRef.current === requestDocId) {
            setDraftEntry({
              docId: requestDocId,
              baseDetail: updated,
              draft: draftFromDetail(updated),
              conflict: null,
            })
          }
        } else {
          const mergedDraft: DocumentEditDraft = {
            ...currentDraft,
            confirmations: { ...currentDraft.confirmations, ...confirmations },
          }
          const stored: StoredDocumentDraft = {
            baseDetail: updated,
            draft: mergedDraft,
            conflict: null,
          }
          if (hasDraftEdits(updated, mergedDraft)) {
            draftStore.set(requestDocId, stored)
          } else {
            draftStore.clear(requestDocId)
          }
          if (mountedRef.current && activeDocIdRef.current === requestDocId) {
            setDraftEntry({ docId: requestDocId, ...stored })
          }
        }
        onChanged()
      } catch (error) {
        if (isNotReadyError(error)) onVaultNotReady(error)
        if (isVersionConflictError(error)) {
          await reloadAfterConflict(targetDetail, currentDraft, activeEntry.baseDetail)
          return
        }
        if (mountedRef.current && activeDocIdRef.current === requestDocId) {
          setActionProblem({
            action: 'confirm',
            message: error instanceof DocumentsApiError ? error.message : 'Could not confirm field.',
            retry: null,
          })
        }
      } finally {
        if (mountedRef.current && activeDocIdRef.current === requestDocId) {
          setActionBusy(null)
        }
      }
    },
    [actionBusy, activeEntry, detail, docId, draftStore, onChanged, onVaultNotReady, queryClient, reloadAfterConflict, saving],
  )

  // A lifecycle write met a newer version: reload the document (never resend the write) and say so by its control.
  // The Retry then repeats the action on the reloaded version, or only the read when the reload failed.
  const reloadForAction = useCallback(
    async (action: DocumentAction) => {
      const requestDocId = docId
      const result = await detailQuery.refetch()
      if (!mountedRef.current || activeDocIdRef.current !== requestDocId) return
      const latest = result.data
      if (result.isError || !latest) {
        setActionProblem({ action, message: 'Changed on the server and could not be reloaded.', retry: 'read' })
        return
      }
      const applies = actionApplies(action, latest)
      setActionProblem({
        action,
        message: `Changed to v${latest.version} on the server.${applies ? ' Retry on this version.' : ''}`,
        retry: applies ? 'action' : null,
      })
      onChanged()
    },
    [detailQuery, docId, onChanged],
  )

  // Runs one lifecycle write with shared busy, conflict, and error handling.
  const runAction = useCallback(
    async (action: Exclude<DocumentAction, 'confirm'>, write: () => Promise<void>, fallback: string) => {
      const requestDocId = docId
      setActionBusy(action)
      setActionProblem(null)
      try {
        await write()
      } catch (error) {
        if (isNotReadyError(error)) onVaultNotReady(error)
        if (isVersionConflictError(error)) {
          await reloadForAction(action)
          return
        }
        if (mountedRef.current && activeDocIdRef.current === requestDocId) {
          setActionProblem({ action, message: error instanceof DocumentsApiError ? error.message : fallback, retry: null })
        }
      } finally {
        if (mountedRef.current && activeDocIdRef.current === requestDocId) {
          setActionBusy(null)
        }
      }
    },
    [docId, onVaultNotReady, reloadForAction],
  )

  const idle = Boolean(detail && activeEntry) && !actionBusy && !saving

  const reprocess = useCallback(async () => {
    if (!idle || !detail || !actionApplies('reprocess', detail)) return
    await runAction(
      'reprocess',
      async () => {
        await reprocessDocument(detail.id, detail.version)
        // The write succeeded; a failed follow-up read shows as the document's read error, never as a resend.
        await detailQuery.refetch()
        onChanged()
      },
      'Could not queue reprocessing.',
    )
  }, [detail, detailQuery, idle, onChanged, runAction])

  const trash = useCallback(async () => {
    if (!idle || !detail || !actionApplies('trash', detail)) return
    await runAction(
      'trash',
      async () => {
        const summary = await trashDocument(detail.id, detail.version)
        draftStore.clear(detail.id)
        onTrashed(summary)
      },
      'Could not move document to trash.',
    )
  }, [detail, draftStore, idle, onTrashed, runAction])

  const restore = useCallback(async () => {
    if (!idle || !detail || !actionApplies('restore', detail)) return
    await runAction(
      'restore',
      async () => {
        const summary = await restoreDocument(detail.id, detail.version)
        draftStore.clear(detail.id)
        onRestored(summary)
      },
      'Could not restore document.',
    )
  }, [detail, draftStore, idle, onRestored, runAction])

  // The problem's Retry: the read alone, or the same action on the current version. Never automatic.
  const retryProblem = useCallback(() => {
    if (actionProblem?.retry === 'read') void reloadForAction(actionProblem.action)
    else if (actionProblem?.retry === 'action') {
      if (actionProblem.action === 'reprocess') void reprocess()
      else if (actionProblem.action === 'trash') void trash()
      else if (actionProblem.action === 'restore') void restore()
    }
  }, [actionProblem, reloadForAction, reprocess, restore, trash])

  const purge = useCallback(
    async (confirmationInput: string, complete: (afterClose?: () => void) => void) => {
      if (!detail || !activeEntry || !detail.deleted_at || purgeBusy) return
      const requestDocId = docId
      const expectedToken = purgeConfirmationToken(detail.id)
      if (confirmationInput.trim() !== expectedToken) {
        setPurgeError(`Type ${expectedToken} exactly to confirm permanent deletion.`)
        return
      }
      setPurgeBusy(true)
      setPurgeError(null)
      try {
        const receipt = await purgeDocument(detail.id, detail.version, expectedToken)
        draftStore.clear(requestDocId)
        complete(() => onPurged(receipt))
      } catch (error) {
        if (isNotReadyError(error)) onVaultNotReady(error)
        let message = error instanceof DocumentsApiError ? error.message : 'Could not permanently delete document.'
        if (isVersionConflictError(error)) {
          const latest = await detailQuery.refetch()
          message =
            !latest.isError && latest.data
              ? `Document changed to v${latest.data.version}. Review the current state before deleting permanently.`
              : 'Document changed on the server. Reload before deleting permanently.'
        }
        if (mountedRef.current && activeDocIdRef.current === requestDocId) setPurgeError(message)
      } finally {
        if (mountedRef.current && activeDocIdRef.current === requestDocId) {
          setPurgeBusy(false)
        }
      }
    },
    [activeEntry, detail, detailQuery, docId, draftStore, onPurged, onVaultNotReady, purgeBusy],
  )

  const baseDetail = activeEntry?.baseDetail ?? null
  const draft = activeEntry?.draft ?? null
  const conflict = activeEntry?.conflict ?? null
  const dirty = Boolean(baseDetail && draft && isDraftDirty(baseDetail, draft))

  return {
    detail,
    baseDetail,
    draft,
    conflict,
    dirty,
    isLoading: detailQuery.isLoading,
    isError: detailQuery.isError,
    error: detailQuery.error,
    refetch: detailQuery.refetch,
    saving,
    formError,
    actionBusy,
    actionProblem,
    retryProblem,
    readFetching: detailQuery.isFetching,
    purgeBusy,
    purgeError,
    setPurgeError,
    updateDraft,
    resetDraftTo,
    saveDraft,
    quickConfirm,
    reprocess,
    trash,
    restore,
    purge,
  }
}
