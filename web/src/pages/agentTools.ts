// Keep these keys in sync with the backend's TOOLS and MUTATIONS registries.
export const toolVerbs = {
  tasks_projects: ['Listing projects', 'Listed projects', 'projects'],
  tasks_project: ['Reading project', 'Read project', 'projects'],
  tasks_arcs: ['Listing arcs', 'Listed arcs', 'arcs'],
  tasks_arc: ['Reading arc', 'Read arc', 'arcs'],
  tasks_tickets: ['Listing tickets', 'Listed tickets', 'tickets'],
  tasks_ticket: ['Reading ticket', 'Read ticket', 'tickets'],
  tasks_comments: ['Reading comments', 'Read comments', 'comments'],
  tasks_docs: ['Listing task docs', 'Listed task docs', 'task docs'],
  tasks_doc: ['Reading task doc', 'Read task doc', 'task docs'],
  artifacts_files: ['Browsing artifacts', 'Browsed artifacts', 'artifacts'],
  artifacts_file: ['Inspecting artifact', 'Inspected artifact', 'artifacts'],
  artifacts_text: ['Reading artifact text', 'Read artifact text', 'artifacts'],
  pages_list: ['Checking pages', 'Checked pages', 'pages'],
  pages_show: ['Reading page', 'Read page', 'pages'],
  pages_history: ['Reading page history', 'Read page history', 'page history'],
  board_list: ['Listing boards', 'Listed boards', 'boards'],
  board_scene: ['Reading board', 'Read board', 'boards'],
  board_history: ['Reading board history', 'Read board history', 'board history'],
  artifacts_trash_list: ['Checking artifact trash', 'Checked artifact trash', 'artifact trash'],
  relay_addresses: ['Listing relay addresses', 'Listed relay addresses', 'relay addresses'],
  relay_inbox: ['Reading relay inbox', 'Read relay inbox', 'relay inbox'],
  activity_list: ['Checking activity', 'Checked activity', 'activity'],
  activity_show: ['Reading activity details', 'Read activity details', 'activity'],
  tasks_comment: ['Adding comment', 'Added comment'],
  tasks_edit: ['Updating ticket', 'Updated ticket'],
  artifacts_trash: ['Moving artifact to trash', 'Moved artifact to trash'],
  artifacts_restore: ['Restoring artifact', 'Restored artifact'],
  board_apply: ['Updating board', 'Updated board'],
  board_undo: ['Undoing board change', 'Undid board change'],
  pages_publish: ['Publishing page', 'Published page'],
  pages_update: ['Updating page', 'Updated page'],
  relay_send: ['Sending relay message', 'Sent relay message'],
} as const satisfies Record<string, readonly [running: string, done: string, source?: string]>

export function toolWords(name: string): readonly [running: string, done: string, source?: string] {
  return Object.hasOwn(toolVerbs, name) ? toolVerbs[name as keyof typeof toolVerbs] : ['Running step', 'Completed step']
}
