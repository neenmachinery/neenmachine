import { type ContextRef } from './agentApi'

export const workspacePrompts = ['Find blockers', 'Recap recent activity', 'Find a page', 'Draft a checklist']

const routePrompts: Record<string, string[]> = {
  tasks: ['Find blocked tasks', 'Summarize open tasks', 'Find recently updated tasks'],
  artifacts: ['Summarize recent uploads', 'Find a file', 'Find related artifacts'],
  pages: ['Find a workspace page', 'Summarize recent pages', 'Find pages with open notes'],
  board: ['Find a board', 'Summarize recent board changes', 'Find boards for an active project'],
  activity: ['Summarize recent activity', 'Find recent failures', 'Find recent task updates'],
}
const contextPrompts: Record<ContextRef['kind'], string[]> = {
  ticket: ['Draft a checklist for this ticket', 'Find related comments', 'Check this ticket for blockers'],
  artifact: ['Summarize this artifact', 'Find related files', 'Explain what this file is for'],
  page: ['Summarize key takeaways', 'List open reader notes', 'Find pages related to this one'],
  board: ['Summarize this board', 'List open items on this board', 'Identify next steps for this board'],
  activity: ['Explain this event', 'Find related activity', 'Summarize what changed'],
}

export function dockPrompts(pathname: string, context?: ContextRef) {
  return context ? contextPrompts[context.kind] : routePrompts[pathname.split('/')[1]] ?? workspacePrompts
}
