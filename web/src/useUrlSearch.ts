import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useLocation, useSearchParams } from 'react-router'

// box: the text in the search box. seen: the location key last committed. written: the q this page last put in the URL.
export type SearchSync = { box: string; seen: string; written: string }

// A location `key` with URL q was committed. Only a new location can reach the box, and only when this page did not write it.
export function followUrl(state: SearchSync, q: string, key: string): SearchSync {
  if (key === state.seen) return state
  if (q === state.written) return { ...state, seen: key }
  return { box: q, seen: key, written: q }
}

// A search box kept in the URL q, written 250 ms after the last key. A navigation from elsewhere (back, a link) wins.
// `drop` names the params a new search makes stale; `dropWhenCleared` the ones that mean nothing without a search.
export function useUrlSearch({ drop, dropWhenCleared = [], trim = false }: { drop: string[]; dropWhenCleared?: string[]; trim?: boolean }) {
  const [params, setParams] = useSearchParams()
  const { key } = useLocation()
  const q = params.get('q') ?? ''
  const [box, setBox] = useState(q)
  const seen = useRef(key)
  // Set in the timer, before the URL commits, so it lives in a ref.
  const written = useRef(q)

  // Decide on commit, not in render: concurrent renders can show an older location after a newer one.
  // A layout effect, so the box changes before paint and before a pending timer can fire.
  useLayoutEffect(() => {
    const next = followUrl({ box, seen: seen.current, written: written.current }, q, key)
    seen.current = next.seen
    written.current = next.written
    if (next.box !== box) setBox(next.box)
  }, [key])

  useEffect(() => {
    const value = trim ? box.trim() : box
    if (value === written.current) return
    const timer = window.setTimeout(() => {
      written.current = value
      setParams((current) => {
        const params = new URLSearchParams(current)
        if (value) params.set('q', value)
        else {
          params.delete('q')
          for (const name of dropWhenCleared) params.delete(name)
        }
        for (const name of drop) params.delete(name)
        return params
      }, { replace: true, preventScrollReset: true })
    }, 250)
    return () => window.clearTimeout(timer)
  }, [box, setParams])

  return [box, setBox] as const
}
