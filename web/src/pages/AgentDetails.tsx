// NM-309: the one quiet details entry of an agent surface. Facts a reader rarely needs (ids, revisions, counts, config)
// live inside it, closed by default; the surface itself shows only its content and its main action.
import type { ReactNode } from 'react'
import { Glyph } from '../ui'

export function AgentDetails({ label = 'details', className = '', children }: { label?: ReactNode; className?: string; children: ReactNode }) {
  return <details className={`agent-details group min-w-0 font-mono text-2xs text-muted ${className}`}>
    <summary className="flex min-h-target-pointer w-fit cursor-pointer list-none items-center gap-[6px] outline-none focus-visible:focus-indicator pointer-coarse:min-h-target-coarse [&::-webkit-details-marker]:hidden">
      <span className="shrink-0 [&>.glyph]:size-[13px] motion-safe:transition-transform motion-safe:duration-150 group-open:rotate-90"><Glyph name="chevron" /></span>
      {label}
    </summary>
    <div className="grid min-w-0 gap-1 pb-1.5 wrap-anywhere">{children}</div>
  </details>
}
