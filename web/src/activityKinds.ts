// The reader's names of activity event kinds, shared by /activity and the agent's watchers.
const labels: ReadonlyMap<string, string> = new Map(Object.entries({
  pr_opened: 'PR opened', pr_closed: 'PR closed', pr_merged: 'PR merged', pr_reopened: 'PR reopened',
  review: 'PR review', issue_opened: 'issue opened', issue_created: 'issue created',
  issue_assigned: 'issue assigned', issue_state: 'issue state changed', issue_closed: 'issue closed',
  comment: 'comment', push: 'push', create: 'branch or tag created', release: 'release', deploy: 'deploy',
  run_failed: 'run failed', service_down: 'service down', service_up: 'service recovered', disk_low: 'low disk space',
  doctor_failed: 'doctor failed', doctor_ok: 'doctor passes', backup_stale: 'backup stale', backup_ok: 'backup current',
  ci_failed: 'CI failed', ci_fixed: 'CI fixed', ci_completed: 'CI finished',
  artifact_uploaded: 'artifact uploaded',
  ticket_created: 'ticket created', ticket_status_changed: 'ticket status changed',
  ticket_commented: 'ticket comment', project_deleted: 'project deleted',
  page_published: 'page published', page_updated: 'page updated',
  page_restored: 'page restored', page_noted: 'page note',
  board_created: 'board created', board_renamed: 'board renamed',
  board_updated: 'board updated', board_trashed: 'board trashed',
  board_restored: 'board restored',
  document_failed: 'document failed', expiry_due: 'document expiry due', tax_packet_due: 'tax packet due',
}))

export const kindLabel = (kind: string) => labels.get(kind) ?? kind.replaceAll('_', ' ')
