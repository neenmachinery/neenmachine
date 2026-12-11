import { metaStyle } from '../ui'
import type { ReactNode } from 'react'
import { Markdown } from '../Markdown'
import { Ago } from '../Time'
import type { Author, Comment, Ticket } from './tasksApi'
import { StatusGlyph } from './tasksFilters'

export const by = ({ name, login }: Author) => (login && login !== name ? `${name} (${login})` : name)

export function TicketIdentity({ ticket, project }: { ticket: Pick<Ticket, 'key' | 'status'>; project: ReactNode }) {
  return <p className="mx-0 mt-0 mb-[8px] flex items-center gap-[8px] font-mono text-[12px]/[18px] font-medium text-muted [.tasks-panel_&]:flex-wrap [.tasks-panel_&>a]:text-inherit pointer-coarse:[.tasks-panel_&>a]:inline-flex pointer-coarse:[.tasks-panel_&>a]:min-w-(--spacing-target-coarse) pointer-coarse:[.tasks-panel_&>a]:min-h-(--spacing-target-coarse) pointer-coarse:[.tasks-panel_&>a]:items-center [.tasks-panel_&>a]:focus-visible:outline-offset-[-2px]"><StatusGlyph status={ticket.status} /><span className="font-mono text-[12px]/[18px] shrink-0 text-muted font-normal">{ticket.key}</span>{project}</p>
}

export function TicketDescription({ body }: { body: string }) {
  return body ? <Markdown text={body} /> : <p className="text-muted mt-5 mb-0 mx-0">no description.</p>
}

export function TicketComment({ comment, className = '', label, children }: {
  comment: Comment; className?: string; label?: string; children?: ReactNode
}) {
  return <article className={`comment mt-4 ${className || 'border-t border-line-soft pt-3'}`}>
    <p className={`${metaStyle} m-0 [.tasks-comments_.comment_&]:gap-x-[1ch] text-[.9em] [.event-detail_&]:mt-[.35rem] [.event-detail_&]:text-[12px]`}>{label && <span>{label}</span>}<strong>{by(comment.author)}</strong><Ago iso={comment.created_at} /></p>
    <Markdown text={comment.body} />
    {children}
  </article>
}
