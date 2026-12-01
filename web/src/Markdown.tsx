import { lazy, Suspense } from 'react'
import type { MarkdownProps } from './MarkdownView'

// The markdown stack (parser, sanitizer, HTML parser) is large: it loads with the first body shown.
const View = lazy(() => import('./MarkdownView').then((module) => ({ default: module.Markdown })))

export function Markdown(props: MarkdownProps) {
  return <Suspense fallback={<p className="muted" role="status">loading…</p>}><View {...props} /></Suspense>
}
