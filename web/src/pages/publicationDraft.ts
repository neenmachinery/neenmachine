import { useEffect, useRef, useState } from 'react'
import { useBlocker, useLocation } from 'react-router'
import { publicationDraftStorage, type DraftFields, type SavedDraft } from './publicationDraftStorage'

export function usePublicationDraft(entity: string, version: string, initial: DraftFields, busy: boolean) {
  const { pathname } = useLocation()
  const [storage] = useState(() => publicationDraftStorage(sessionStorage, pathname, entity))
  const [restored] = useState(() => storage.read())
  const [draft, setDraft] = useState<SavedDraft>(() => restored ?? { ...initial, version, savedAt: Date.now() })
  const [dirty, setDirty] = useState(!!restored)
  const pending = useRef<SavedDraft | undefined>(undefined)
  const timer = useRef<number | undefined>(undefined)
  const flush = () => {
    window.clearTimeout(timer.current)
    if (pending.current) storage.save(pending.current)
    pending.current = undefined
  }

  const blocker = useBlocker(({ currentLocation, nextLocation, historyAction }) =>
    (busy || dirty || historyAction === 'POP') && currentLocation.key !== nextLocation.key)
  useEffect(() => {
    if (!dirty && !busy) return
    function unload(event: BeforeUnloadEvent) {
      flush()
      event.preventDefault()
      event.returnValue = ''
    }
    window.addEventListener('beforeunload', unload)
    window.addEventListener('pagehide', flush)
    return () => {
      window.removeEventListener('beforeunload', unload)
      window.removeEventListener('pagehide', flush)
    }
  }, [dirty, busy])
  useEffect(() => flush, [])

  function edit(fields: Partial<DraftFields>) {
    const next = { ...(pending.current ?? draft), ...fields, version, savedAt: Date.now() }
    setDraft(next)
    setDirty(true)
    pending.current = next
    window.clearTimeout(timer.current)
    timer.current = window.setTimeout(flush, 250)
  }

  function clear(reset = false) {
    window.clearTimeout(timer.current)
    pending.current = undefined
    storage.clear()
    setDirty(false)
    if (reset) setDraft({ ...initial, version, savedAt: Date.now() })
  }

  return { draft, dirty, stale: dirty && draft.version !== version, blocker, edit, flush, clear }
}
