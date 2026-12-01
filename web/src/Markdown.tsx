import { lazy, Suspense, useEffect } from 'react'
import type { MarkdownProps } from './MarkdownView'

// The markdown stack (parser, sanitizer, HTML parser) is large: it loads with the first body shown.
let loaded: typeof import('./MarkdownView') | undefined
const load = () => import('./MarkdownView').then((module) => (loaded = module))
const View = lazy(() => load().then((module) => ({ default: module.Markdown })))

// Pages with a detail panel fetch the stack while the browser is idle, so the first panel opens at once.
export function usePrefetchMarkdown() {
  useEffect(() => {
    const idle = window.requestIdleCallback ?? ((run: () => void) => setTimeout(run, 1)) // Safari has none.
    idle(() => void load())
  }, [])
}

export function Markdown(props: MarkdownProps) {
  // Once loaded, render it directly: a lazy component suspends on its first render even when its module
  // is ready, and React then holds the fallback for at least 300 ms.
  if (loaded) return <loaded.Markdown {...props} />
  return <Suspense fallback={<p className="muted" role="status">loading…</p>}><View {...props} /></Suspense>
}
