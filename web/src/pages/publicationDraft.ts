import { useState } from 'react'
import { useLocation } from 'react-router'
import { draftKey, readSessionDraft, useDraftNavigation, useDraftUnload, useSessionDraft } from '../sessionDraft'

type DraftFields = {
  kind: 'upload' | 'artifact' | 'folder'
  source: string
  name: string
  title: string
  step: 1 | 2
  awaitingResult?: boolean
}

export function publicationFields({ kind, source, name, title, step, awaitingResult }: Record<string, unknown>): DraftFields | undefined {
  if ((kind === 'upload' || kind === 'artifact' || kind === 'folder') &&
    typeof source === 'string' && typeof name === 'string' && typeof title === 'string' &&
    (step === 1 || step === 2) && (awaitingResult === undefined || typeof awaitingResult === 'boolean')) {
    return { kind, source, name, title, step, awaitingResult }
  }
}

// A new-page draft kept on this route (closed with "close and keep draft").
export const keptPublication = (pathname: string) => !!readSessionDraft(draftKey('publication', pathname, 'new'), publicationFields)

export function usePublicationDraft(entity: string, version: string, initial: DraftFields, busy: boolean) {
  const { pathname } = useLocation()
  const key = draftKey('publication', pathname, entity)
  const slot = useSessionDraft(key, () => readSessionDraft(key, publicationFields))
  const [clean, setClean] = useState(() => ({ ...initial, savedAt: Date.now() }))
  const draft = slot.record ?? clean
  const dirty = !!slot.record
  const navigation = useDraftNavigation(() => busy || slot.dirty(), true)
  useDraftUnload(dirty || busy, slot.flush)

  function edit(fields: Partial<DraftFields>) {
    const next = { ...(slot.get() as DraftFields | undefined ?? draft), ...fields }
    // A draft is something the user chose or typed; a source kind alone is not one.
    if (next.source || next.name || next.title) return slot.save(next, version)
    if (slot.record) slot.clear()
    setClean({ ...next, savedAt: Date.now() })
  }
  function clear(reset = false) {
    setClean(reset ? { ...initial, savedAt: Date.now() } : draft)
    slot.clear()
  }

  return { draft, dirty, stale: !!slot.record && slot.record.version !== version, navigation, edit, flush: slot.flush, clear }
}
