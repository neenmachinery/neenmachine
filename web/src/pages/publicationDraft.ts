import { useState } from 'react'
import { useLocation } from 'react-router'
import { draftKey, readSessionDraft, useDraftBlocker, useDraftUnload, useSessionDraft } from '../sessionDraft'

type DraftFields = {
  kind: '' | 'upload' | 'artifact' | 'folder'
  source: string
  name: string
  title: string
  step: 1 | 2 | 3
  awaitingResult?: boolean
}

export function publicationFields({ kind, source, name, title, step, awaitingResult }: Record<string, unknown>): DraftFields | undefined {
  if ((kind === '' || kind === 'upload' || kind === 'artifact' || kind === 'folder') &&
    typeof source === 'string' && typeof name === 'string' && typeof title === 'string' &&
    (step === 1 || step === 2 || step === 3) && (awaitingResult === undefined || typeof awaitingResult === 'boolean')) {
    return { kind, source, name, title, step, awaitingResult }
  }
}

export function usePublicationDraft(entity: string, version: string, initial: DraftFields, busy: boolean) {
  const { pathname } = useLocation()
  const key = draftKey('publication', pathname, entity)
  const slot = useSessionDraft(key, () => readSessionDraft(key, publicationFields))
  const [clean, setClean] = useState(() => ({ ...initial, savedAt: Date.now() }))
  const draft = slot.record ?? clean
  const dirty = !!slot.record
  const blocker = useDraftBlocker(() => busy || slot.dirty(), true)
  useDraftUnload(dirty || busy, slot.flush)

  function edit(fields: Partial<DraftFields>) { slot.save({ ...(slot.get() ?? draft), ...fields }, version) }
  function clear(reset = false) {
    setClean(reset ? { ...initial, savedAt: Date.now() } : draft)
    slot.clear()
  }

  return { draft, dirty, stale: !!slot.record && slot.record.version !== version, blocker, edit, flush: slot.flush, clear }
}
