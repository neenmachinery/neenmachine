import { useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react'
import { type DataRouter, type Location, useLocation, useSearchParams } from 'react-router'

// The one owner of URL search-param writes and shared navigation intent. test/url-owner.test.ts fails on any other history or param write in src/.
//
//   useUrlParams()                  the committed params, to read.
//   setUrlParams(changes, how?)     change some params of this page. null or '' deletes a key; an array repeats it.
//                                   replace by default (refining the view: filters, search, j/k, close, after a delete);
//                                   `{ push: true }` only for an explicit open (a row click, a new item, a view or tab).
//   useUrlHref()(changes)           the href of this page with changed params, for a link's `href` (modified clicks).
//   useUrlSearch({ drop, trim? })   a search box kept in `q`, written 250 ms after the last key; `drop` names the
//                                   params a new search makes stale. One box per page.
//   useNavigationIntent()           read-only navigation intent snapshot (committed, destination, pending, kind, token).
//   selectRow(params, id)           the changes that open row `id` (or close with null), dropping the old row's `tab`.
//
// Rules, so two writers can never undo each other:
// - A write lands only on the entry the user sees: any param write (a filter, a row click, j/k, a search) is refused,
//   resolving null, while a Back/Forward or a navigation the owner did not start is pending. A Back drops the text not
//   yet written, with the entry it was typed on.
// - Before a pending non-POP navigation commits, an active search box's unwritten text is flushed into the history entry
//   being left via native history.replaceState, preserving complete native history.state and dropped params. If that
//   pending navigation is canceled while still on the old entry, router state reconciles once idle.
// - Writes compose: a write while the owner's own write is pending builds on it, is a push if either is, and keeps
//   that write's state (such as Finder's `finderPath`) unless `how.state` is given.
// - A write that does not name `q` carries the box's unwritten text with it (so a row click keeps the search); a write
//   that names `q` sets the box. Any commit the owner did not write (Back, Forward, a link) resets the box to its q.
// - A replace keeps the entry's state unless `how.state` is given; a new push carries only `how.state`. A push to the
//   URL already shown is a replace.
//
// Not param writes, so not owned here: a link or `navigate()` to a complete URL (another page, or a same-page URL built
// from scratch such as `folderUrl(id)`; the box adopts its q), `navigate(-1)` and the reader's `navigation.traverseTo`
// (history steps), the pages loader's redirect of an old `?id=` link (a path change), `location.assign` (other origins).
// Known gap: a URL built in a variable from `useLocation().search` and passed to `navigate()` is not caught by the check.

export type ParamChanges = Record<string, string | readonly string[] | null>
type How = { push?: boolean; state?: unknown }
// The router's view at the time of a write: `entry` is the browser entry's key, `pending` a navigation under way.
export type Snapshot = { entry: string; location: Location; pending: Location | null; own: { href: string; push: boolean } | null }
// The box's text not yet in the URL, and the params a new search drops.
export type Unwritten = { text: string; drop: readonly string[] } | null
export type Plan = { to: string; push: boolean; state: unknown }
export type NavigationKind = 'idle' | 'push' | 'replace' | 'pop' | 'rebound'
export type NavigationIntent = {
  token: number
  committed: Location
  destination: Location
  pending: boolean
  kind: NavigationKind
}
export type IntentTracker = { intent: NavigationIntent; pendingId: string | null }
export type FlushSnapshot = Snapshot & { kind: NavigationKind; historyState: unknown }
export type FlushPlan = { to: string; href: string; state: unknown; key: string }

let router: DataRouter | undefined
let detach: (() => void) | undefined
// The owner's last write that has not committed yet.
let own: { href: string; push: boolean } | null = null
type Flushed = { key: string; href: string; to: string; locationState: unknown }
let flushed: Flushed | null = null
type Box = { value: string; written: string; drop: readonly string[]; trim: boolean; timer?: ReturnType<typeof setTimeout>; show: (value: string) => void }
let box: Box | undefined
const intentListeners = new Set<() => void>()
let intentTracker: IntentTracker | undefined

const text = (b: Box) => b.trim ? b.value.trim() : b.value
const unwritten = (b: Box | undefined) => b && text(b) !== b.written ? b : undefined
const locationId = (loc: Location) => `${loc.key}\0${loc.pathname}${loc.search}${loc.hash}`
const historyEntry = (fallback: string) => typeof window !== 'undefined' ? (window.history.state?.key ?? 'default') : fallback
const currentHistoryState = () => typeof window !== 'undefined' ? window.history.state : null

function cloneHistoryState(state: unknown): unknown {
  if (state === null || typeof state !== 'object') return state
  if (typeof structuredClone === 'function') {
    try { return structuredClone(state) } catch {}
  }
  return Array.isArray(state) ? [...state] : { ...(state as Record<string, unknown>) }
}

export const hrefOf = ({ pathname, search }: Pick<Location, 'pathname' | 'search'>) => {
  const query = new URLSearchParams(search).toString()
  return query ? `${pathname}?${query}` : pathname
}

export function applyChanges(params: URLSearchParams, changes: ParamChanges) {
  const next = new URLSearchParams(params)
  for (const [name, value] of Object.entries(changes)) {
    if (typeof value === 'string' && value) next.set(name, value)
    else next.delete(name)
    if (Array.isArray(value)) for (const item of value) next.append(name, item)
  }
  return next
}

export const selectRow = (params: URLSearchParams, id: string | null): ParamChanges =>
  id === params.get('id') ? { id } : { id, tab: null }

function planState(how: How, push: boolean, pendingPush: boolean, location: Location, at: Location): unknown {
  if ('state' in how) return how.state
  if (push && !pendingPush) return undefined
  if (!push && pendingPush) return location.state
  return at.state
}

// Where a write goes, or null when it must not land. Pure, so test/url-params.test.ts can drive every rule.
export function planWrite({ entry, location, pending, own }: Snapshot, changes: ParamChanges, how: How, box: Unwritten): Plan | null {
  // The browser already shows another entry (a Back or Forward the router has not committed).
  if (entry !== location.key) return null
  const mine = pending && own && hrefOf(pending) === own.href ? own : null
  // Someone else's navigation is under way: the user is leaving, and a write would cancel it.
  if (pending && !mine) return null
  const at = mine ? pending! : location
  const all: ParamChanges = { ...changes }
  if (box && !('q' in changes)) {
    all.q = box.text
    for (const name of box.drop) if (!(name in changes)) all[name] = null
  }
  const to = hrefOf({ pathname: at.pathname, search: applyChanges(new URLSearchParams(at.search), all).toString() })
  const push = !!(how.push || mine?.push) && to !== hrefOf(location)
  const state = planState(how, push, Boolean(mine?.push), location, at)
  return { to, push, state }
}

// Classify pending navigation kind from router state and browser-entry identity.
export function classifyNavigation(
  entry: string,
  location: Location,
  navigation: Pick<DataRouter['state']['navigation'], 'state' | 'historyAction'>,
): NavigationKind {
  if (navigation.state === 'idle') return 'idle'
  if (entry !== location.key || navigation.historyAction === 'POP') return 'pop'
  if (navigation.historyAction === 'REPLACE') return 'replace'
  return 'push'
}

// Advance the read-only navigation-intent snapshot. `token` changes once per navigation attempt;
// settlement of an already-pending attempt keeps the same token.
export function advanceIntent(
  prev: IntentTracker,
  { entry, location, navigation }: { entry: string; location: Location; navigation: Pick<DataRouter['state']['navigation'], 'state' | 'location' | 'historyAction'> },
): IntentTracker {
  const kind = classifyNavigation(entry, location, navigation)
  if (navigation.state !== 'idle' && navigation.location) {
    const dest = navigation.location
    const id = `${kind}\0${locationId(dest)}`
    const sameAttempt = prev.intent.pending && prev.pendingId === id
    if (sameAttempt && prev.intent.committed === location && prev.intent.destination === dest && prev.intent.kind === kind) {
      return prev
    }
    const token = sameAttempt ? prev.intent.token : prev.intent.token + 1
    return {
      intent: { token, committed: location, destination: dest, pending: true, kind },
      pendingId: id,
    }
  }
  if (!prev.intent.pending && prev.intent.committed === location) return prev
  const committedChanged = locationId(prev.intent.committed) !== locationId(location)
  const token = !prev.intent.pending && committedChanged ? prev.intent.token + 1 : prev.intent.token
  return {
    intent: { token, committed: location, destination: location, pending: false, kind: 'idle' },
    pendingId: null,
  }
}

// Pure plan for flushing unwritten debounced search into the entry being left before a non-POP navigation commits.
export function planSearchFlush(snapshot: FlushSnapshot, box: Unwritten): FlushPlan | null {
  if (!box || !snapshot.pending) return null
  if (snapshot.kind === 'pop' || snapshot.entry !== snapshot.location.key) return null
  if (snapshot.own && hrefOf(snapshot.pending) === snapshot.own.href) return null
  const changes: ParamChanges = { q: box.text }
  for (const name of box.drop) changes[name] = null
  const search = applyChanges(new URLSearchParams(snapshot.location.search), changes).toString()
  const href = search ? `${snapshot.location.pathname}?${search}` : snapshot.location.pathname
  if (href === hrefOf(snapshot.location)) return null
  return {
    to: `${href}${snapshot.location.hash}`,
    href,
    state: cloneHistoryState(snapshot.historyState),
    key: snapshot.location.key,
  }
}

function initialTracker(state: DataRouter['state']): IntentTracker {
  const base: IntentTracker = {
    intent: { token: 0, committed: state.location, destination: state.location, pending: false, kind: 'idle' },
    pendingId: null,
  }
  return advanceIntent(base, {
    entry: historyEntry(state.location.key),
    location: state.location,
    navigation: state.navigation,
  })
}

function notifyIntent() {
  for (const listener of intentListeners) listener()
}

function subscribeIntent(listener: () => void) {
  intentListeners.add(listener)
  return () => { intentListeners.delete(listener) }
}

function getNavigationIntent(): NavigationIntent {
  if (!intentTracker) throw new Error('attachRouter first')
  return intentTracker.intent
}

export function useNavigationIntent(): NavigationIntent {
  return useSyncExternalStore(subscribeIntent, getNavigationIntent)
}

function flushLeavingEntry(entry: string, location: Location, pending: Location, kind: NavigationKind) {
  const pendingBox = unwritten(box)
  const plan = planSearchFlush({
    entry, location, pending, kind, own, historyState: currentHistoryState(),
  }, pendingBox ? { text: text(pendingBox), drop: pendingBox.drop } : null)
  if (!plan || !pendingBox) return
  clearTimeout(pendingBox.timer)
  pendingBox.timer = undefined
  if (typeof window === 'undefined' || typeof window.history?.replaceState !== 'function') return
  window.history.replaceState(plan.state, '', plan.to)
  pendingBox.written = text(pendingBox)
  flushed = { key: plan.key, href: plan.href, to: plan.to, locationState: location.state }
}

function reconcileCanceledFlush(next: DataRouter, entry: string, location: Location) {
  if (!flushed) return
  const pendingFlush = flushed
  flushed = null
  if (location.key !== pendingFlush.key || hrefOf(location) === pendingFlush.href || entry !== pendingFlush.key) return
  queueMicrotask(() => {
    if (router !== next) return
    const state = router.state
    if (state.navigation.state !== 'idle') return
    if (state.location.key !== pendingFlush.key || historyEntry(state.location.key) !== pendingFlush.key) return
    if (hrefOf(state.location) === pendingFlush.href) return
    own = { href: pendingFlush.href, push: false }
    void router.navigate(pendingFlush.to, { replace: true, state: pendingFlush.locationState, preventScrollReset: true })
  })
}

// Once, in main.tsx, right after the router is made.
export function attachRouter(next: DataRouter) {
  detach?.()
  router = next
  own = null
  flushed = null
  let seen = next.state.location.key
  intentTracker = initialTracker(next.state)
  notifyIntent()
  detach = next.subscribe(({ location, historyAction, navigation }) => {
    const entry = historyEntry(location.key)
    const prev = intentTracker ?? initialTracker(next.state)
    const nextIntent = advanceIntent(prev, { entry, location, navigation })
    const intentChanged = nextIntent !== prev
    intentTracker = nextIntent

    if (navigation.state !== 'idle' && navigation.location) {
      flushLeavingEntry(entry, location, navigation.location, nextIntent.intent.kind)
    } else {
      reconcileCanceledFlush(next, entry, location)
    }

    if (location.key !== seen) {
      seen = location.key
      const written = historyAction !== 'POP' && own?.href === hrefOf(location)
      if (navigation.state === 'idle') own = null
      // A commit the owner did not write: the box shows its q and drops what was typed for the entry it left.
      if (!written && box) follow(box, new URLSearchParams(location.search).get('q') ?? '')
    } else if (navigation.state === 'idle') {
      own = null
    }

    if (intentChanged) notifyIntent()
  })
}

function follow(b: Box, q: string) {
  clearTimeout(b.timer)
  b.timer = undefined
  b.value = b.written = q
  b.show(q)
}

function write(changes: ParamChanges, how: How, fromBox: boolean): Promise<string | null> {
  if (!router) throw new Error('attachRouter first')
  const { location, navigation } = router.state
  const pending = unwritten(box)
  const plan = planWrite({
    entry: historyEntry(location.key), location, pending: navigation.state === 'idle' ? null : navigation.location, own,
  }, changes, how, !fromBox && pending ? { text: text(pending), drop: pending.drop } : null)
  if (!plan) return Promise.resolve(null)
  const q = 'q' in changes ? (changes.q as string | null) ?? '' : null
  if (box && q !== null && !fromBox) follow(box, q)
  else if (box && (fromBox || pending)) {
    // The box's text is in this write: it is written, and its timer has nothing left to do.
    clearTimeout(box.timer)
    box.timer = undefined
    box.written = q ?? text(box)
  }
  own = { href: plan.to, push: plan.push }
  const target = plan.to
  return router.navigate(target, { replace: !plan.push, state: plan.state, preventScrollReset: true })
    .then(() => router && hrefOf(router.state.location) === target ? target : null)
}

export const setUrlParams = (changes: ParamChanges, how: How = {}) => write(changes, how, false)

export const useUrlParams = () => useSearchParams()[0]

export function useUrlHref() {
  const { pathname, search } = useLocation()
  return (changes: ParamChanges) => hrefOf({ pathname, search: applyChanges(new URLSearchParams(search), changes).toString() })
}

function arm(b: Box) {
  clearTimeout(b.timer)
  b.timer = undefined
  if (!unwritten(b)) return
  b.timer = setTimeout(() => {
    b.timer = undefined
    const changes: ParamChanges = { q: text(b) }
    for (const name of b.drop) changes[name] = null
    void write(changes, {}, true)
  }, 250)
}

export function useUrlSearch({ drop, trim = false }: { drop: readonly string[]; trim?: boolean }) {
  const q = useUrlParams().get('q') ?? ''
  const [value, setValue] = useState(q)
  const mine = useRef<Box>(null)
  mine.current ??= { value: q, written: q, drop, trim, show: setValue }
  useLayoutEffect(() => {
    const b = mine.current!
    if (import.meta.env.DEV && box) throw new Error('useUrlSearch: one search box per page')
    box = b
    return () => {
      clearTimeout(b.timer)
      b.timer = undefined
      if (box === b) box = undefined
    }
  }, [])
  // A write refused while someone else's navigation was pending tries again once it is over (if that kept this page).
  const idle = !useNavigationIntent().pending
  useEffect(() => { if (idle && !mine.current!.timer) arm(mine.current!) }, [idle])
  const type = (next: string) => {
    const b = mine.current!
    b.value = next
    setValue(next)
    arm(b)
  }
  return [value, type] as const
}
