import { createContext, useContext, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useBlocker } from 'react-router'

type DraftMeta = { version: string; savedAt: number }
type Saved<T> = T & DraftMeta
const week = 7 * 24 * 60 * 60 * 1000
const listeners = createContext<Set<ActiveDraft> | null>(null)
export const SessionDraftScope = listeners.Provider

const active = new Map<string, ActiveDraft>()
type ActiveDraft = { matches: (snapshot: string) => boolean; dirty: () => boolean; flush: () => void; clear: () => void
  get(): unknown; save(fields: object, version: string): void }

// One slot per entity. Keep the version in the record so a stale draft is discoverable.
export const draftKey = (scope: 'publication' | 'task', route: string, entity: string) => `nm:${scope}:${JSON.stringify([route, entity])}`

export function readSessionDraft<T>(key: string, fields: (value: Record<string, unknown>) => T | undefined, now = Date.now()): Saved<T> | undefined {
  try {
    const raw = sessionStorage.getItem(key)
    if (raw === null) return
    let value
    try { value = JSON.parse(raw) } catch { /* Invalid JSON is removed like other invalid records. */ }
    if (value && typeof value === 'object' && typeof value.savedAt === 'number' && value.savedAt <= now &&
      now - value.savedAt < week && typeof value.version === 'string' && value.version) {
      const parsed = fields(value)
      if (parsed) return { ...parsed, version: value.version, savedAt: value.savedAt }
    }
    sessionStorage.removeItem(key)
  } catch { /* Disabled storage or quota errors must not make the form unusable. */ }
}

export const hasSessionDraft = (key: string) => active.get(key)?.dirty() ?? false

export function useSessionDraft<T extends object>(key: string, read: () => Saved<T> | undefined) {
  const [restored] = useState(read)
  const [record, setRecord] = useState(restored)
  const scope = useContext(listeners)
  const [slot] = useState(() => {
    let current = restored
    let pending: Saved<T> | undefined
    let timer: number | undefined
    const flush = () => {
      window.clearTimeout(timer)
      if (pending) {
        try { sessionStorage.setItem(key, JSON.stringify(pending)) } catch {}
        pending = undefined
      }
    }
    return {
      get: () => current,
      matches: (snapshot: string) => JSON.stringify(current) === snapshot,
      dirty: () => !!current,
      flush,
      save(fields: T, version: string) {
        current = pending = { ...fields, version, savedAt: Date.now() }
        setRecord(current)
        window.clearTimeout(timer)
        timer = window.setTimeout(flush, 250)
      },
      clear() {
        window.clearTimeout(timer)
        pending = current = undefined
        try { sessionStorage.removeItem(key) } catch {}
        setRecord(undefined)
      },
    }
  })
  useLayoutEffect(() => {
    active.set(key, slot)
    scope?.add(slot)
    return () => { slot.flush(); if (active.get(key) === slot) active.delete(key); scope?.delete(slot) }
  }, [key, scope, slot])
  // Use the live slot so an edit followed immediately by a history action still flushes.
  useEffect(() => {
    if (!record) return
    window.addEventListener('pagehide', slot.flush)
    return () => window.removeEventListener('pagehide', slot.flush)
  }, [!!record, slot])
  // A response may arrive after leaving and reopening the same form. Never erase newer input.
  function submitted() {
    const snapshot = JSON.stringify(slot.get())
    return () => {
      if (!snapshot) return
      const open = active.get(key)
      if (open) {
        if (open.matches(snapshot)) open.clear()
      } else {
        try { if (sessionStorage.getItem(key) === snapshot) sessionStorage.removeItem(key) } catch {}
      }
    }
  }
  return { record, ...slot, submitted }
}

// Change a draft whether or not its form is open; a request that settles after leaving the form still lands in the slot.
export function updateSessionDraft<T extends object>(key: string, read: () => Saved<T> | undefined, version: string, next: (current: Saved<T> | undefined) => T | undefined) {
  const open = active.get(key)
  const current = open ? open.get() as Saved<T> | undefined : read()
  const value = next(current)
  if (value === current) return
  if (open) return value ? open.save(value, version) : open.clear()
  try {
    if (value) sessionStorage.setItem(key, JSON.stringify({ ...value, version, savedAt: Date.now() }))
    else sessionStorage.removeItem(key)
  } catch {}
}

export function useDraftNavigation(dirty: () => boolean, cleanPop = false) {
  const latest = useRef(dirty)
  latest.current = dirty
  type Attempt = { opener: HTMLElement | null; decision: 'pending' | 'cancel' | 'proceed' }
  const attempt = useRef<Attempt>(null)
  const [settled, setSettled] = useState<Attempt | null>(null)
  const blocker = useBlocker(({ currentLocation, nextLocation, historyAction }) => {
    if (currentLocation.key === nextLocation.key || !(latest.current() || cleanPop && historyAction === 'POP')) return false
    const active = document.activeElement
    attempt.current = { opener: active instanceof HTMLElement && active !== document.body && active.isConnected ? active : null, decision: 'pending' }
    return true
  })
  useLayoutEffect(() => {
    if (blocker.state !== 'blocked') {
      attempt.current = null
      setSettled(null)
    }
  }, [blocker.state])

  // Keep this attempt available to Dialog's focus cleanup even after reset.
  const current = attempt.current
  return {
    // The dialog resets its internal closing state at exit. Hide the settled
    // confirmation in that same render, before the router transition commits.
    state: current && current === settled && blocker.state === 'blocked' ? 'unblocked' as const : blocker.state,
    cancel() {
      if (blocker.state === 'blocked' && current?.decision === 'pending') {
        current.decision = 'cancel'
        setSettled(current)
        blocker.reset()
      }
    },
    // Mark proceed before the exit starts; Dialog can resolve final focus before
    // running its after-close action. Run the draft effects and navigation after exit.
    proceed(beforeLeave: () => void) {
      if (blocker.state !== 'blocked' || current?.decision !== 'pending') return
      current.decision = 'proceed'
      return () => {
        setSettled(current)
        beforeLeave()
        blocker.proceed()
      }
    },
    finalFocus() {
      return current?.decision !== 'proceed' && current?.opener?.isConnected ? current.opener : false
    },
  }
}

export function useDraftUnload(dirty: boolean, flush: () => void) {
  useLayoutEffect(() => {
    if (!dirty) return
    function unload(event: BeforeUnloadEvent) {
      flush()
      event.preventDefault()
      event.returnValue = ''
    }
    window.addEventListener('beforeunload', unload)
    return () => window.removeEventListener('beforeunload', unload)
  }, [dirty, flush])
}

export function useDraftScope() {
  const [slots] = useState(() => new Set<ActiveDraft>())
  const navigation = useDraftNavigation(() => [...slots].some(slot => slot.dirty()))
  return { slots, navigation,
    flush: () => slots.forEach(slot => slot.flush()),
    clear: () => slots.forEach(slot => slot.clear()),
  }
}
