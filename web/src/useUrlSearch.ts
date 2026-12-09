import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useLocation, useNavigation, useNavigationType, useSearchParams } from 'react-router'

// box: the text in the search box. seen: the location key last committed. written: the q this page last put in the URL.
export type SearchSync = { box: string; seen: string; written: string }

// A location `key` with URL q was committed. Only a new location can reach the box, and only when this page did not write it.
// Back or Forward (`pop`) always wins: the box shows that entry's q, and typing not yet written there is dropped with it.
export function followUrl(state: SearchSync, q: string, key: string, pop = false): SearchSync {
  if (key === state.seen) return state
  if (q === state.written && !pop) return { ...state, seen: key }
  return { box: q, seen: key, written: q }
}

// A search box kept in the URL q, written 250 ms after the last key. A navigation from elsewhere (back, a link) wins.
// A write lands only on the entry the box shows: none while a navigation is under way, and a Back or Forward drops it.
// `drop` names the params a new search makes stale. `state` is kept on the entry the search writes.
export function useUrlSearch({ drop, trim = false, state }: { drop: string[]; trim?: boolean; state?: unknown }) {
  const [params, setParams] = useSearchParams()
  const { key } = useLocation()
  const pop = useNavigationType() === 'POP'
  const idle = useNavigation().state === 'idle'
  const q = params.get('q') ?? ''
  const [box, setBox] = useState(q)
  const seen = useRef(key)
  // Set in the timer, before the URL commits, so it lives in a ref.
  const written = useRef(q)

  // Decide on commit, not in render: concurrent renders can show an older location after a newer one.
  // A layout effect, so the box changes before paint and before a pending timer can fire.
  useLayoutEffect(() => {
    const next = followUrl({ box, seen: seen.current, written: written.current }, q, key, pop)
    seen.current = next.seen
    written.current = next.written
    if (next.box !== box) setBox(next.box)
  }, [key])

  useEffect(() => {
    const value = trim ? box.trim() : box
    // A write during a pending navigation would replace the entry it is going to and cancel it.
    if (!idle || value === written.current) return
    const timer = window.setTimeout(() => {
      written.current = value
      setParams((current) => {
        const params = new URLSearchParams(current)
        if (value) params.set('q', value)
        else params.delete('q')
        for (const name of drop) params.delete(name)
        return params
      }, { replace: true, preventScrollReset: true, state })
    }, 250)
    // The browser moves to the Back or Forward entry before the router renders its pending state.
    const leave = () => window.clearTimeout(timer)
    window.addEventListener('popstate', leave)
    return () => {
      leave()
      window.removeEventListener('popstate', leave)
    }
  }, [box, setParams, idle])

  return [box, setBox] as const
}
