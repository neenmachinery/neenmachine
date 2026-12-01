import { useEffect, useRef, useState } from 'react'
import { useSearchParams } from 'react-router'

// box: the text in the search box. seen: the URL q at the last render. written: the q this page last put in the URL.
export type SearchSync = { box: string; seen: string; written: string }

// The page rendered with URL q. Only a change of the URL q itself can reach the box, and only when this page did not write it:
// a render between our write and its commit still has the old q, and must not undo keys typed in that gap.
export function followUrl(state: SearchSync, q: string): SearchSync {
  if (q === state.seen) return state
  if (q === state.written) return { ...state, seen: q }
  return { box: q, seen: q, written: q }
}

// A search box kept in the URL q, written 250 ms after the last key. A URL change from elsewhere (back, a link) wins.
// `drop` names the params a new search makes stale; `dropWhenCleared` the ones that mean nothing without a search.
export function useUrlSearch({ drop, dropWhenCleared = [], trim = false }: { drop: string[]; dropWhenCleared?: string[]; trim?: boolean }) {
  const [params, setParams] = useSearchParams()
  const q = params.get('q') ?? ''
  const [box, setBox] = useState(q)
  const [seen, setSeen] = useState(q)
  // Set in the timer, before the URL commits, so it lives in a ref.
  const written = useRef(q)
  const next = followUrl({ box, seen, written: written.current }, q)
  if (next.seen !== seen) {
    setSeen(next.seen)
    written.current = next.written
    // Only a URL change from elsewhere sets the box; our own echo leaves it (and keys queued since) alone.
    if (next.box !== box) setBox(next.box)
  }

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
