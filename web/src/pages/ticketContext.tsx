import { metaStyle } from '../ui'
import type { ReactNode } from 'react'
import { Markdown } from '../Markdown'
import { Ago } from '../Time'
import type { Author, Comment, Ticket } from './tasksApi'
import { StatusGlyph } from './tasksFilters'

export const by = ({ name, login }: Author) => (login && login !== name ? `${name} (${login})` : name)

export function TicketIdentity({ ticket, project }: { ticket: Pick<Ticket, 'key' | 'status'>; project: ReactNode }) {
  return <p className="event-kind"><StatusGlyph status={ticket.status} /><span className="tasks-key">{ticket.key}</span>{project}</p>
}

export function TicketDescription({ body }: { body: string }) {
  return body ? <Markdown text={body} /> : <p className="muted tasks-empty">no description.</p>
}

export function TicketComment({ comment, className = '', label, children }: {
  comment: Comment; className?: string; label?: string; children?: ReactNode
}) {
  return <article className={className ? `comment ${className}` : 'comment'}>
    <p className={`${metaStyle} m-0 [.tasks-comments_.comment_&]:gap-x-[1ch] text-[.9em] [.event-detail_&]:mt-[.35rem] [.event-detail_&]:text-[12px]`}>{label && <span>{label}</span>}<strong>{by(comment.author)}</strong><Ago iso={comment.created_at} /></p>
    <Markdown text={comment.body} />
    {children}
  </article>
}
