import { lazy, Suspense, useEffect } from 'react'
import type { MarkdownProps } from './MarkdownView'

// The markdown stack (parser, sanitizer, HTML parser) is large: it loads with the first body shown.
const load = () => import('./MarkdownView')
const View = lazy(() => load().then((module) => ({ default: module.Markdown })))

// Pages with a detail panel fetch the stack while the browser is idle, so the first panel opens at once.
export function usePrefetchMarkdown() {
  useEffect(() => {
    const idle = window.requestIdleCallback ?? ((run: () => void) => setTimeout(run, 1)) // Safari has none.
    idle(() => void load())
  }, [])
}

export function Markdown(props: MarkdownProps) {
  return <Suspense fallback={<p className="muted" role="status">loading…</p>}><View {...props} /></Suspense>
}
