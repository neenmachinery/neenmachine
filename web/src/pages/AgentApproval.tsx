import { useId } from 'react'
import { Button } from '../ui'
import { type Approval } from './agentApi'
import type { useAgentApprovals } from './useAgentApprovals'

export type Approvals = ReturnType<typeof useAgentApprovals>
const labels: Record<Approval['state'], string> = {
  pending: 'needs approval', approved: 'approved', denied: 'denied', expired: 'expired',
  engine_restarted: 'not run - engine restarted', stale: 'not run - target changed (stale)',
}

export function ApprovalCard({ approval, approvals }: { approval: Approval; approvals: Approvals }) {
  const title = useId()
  const { id, action, target, changes, body, reversible, undo, state } = approval
  const busy = approvals.busy.has(id)
  return <article className="agent-approval" aria-labelledby={title}>
    <div className="agent-approval-heading"><strong id={title}>{action}</strong><span role="status">{labels[state]}</span></div>
    <p className="agent-exact">{target.label}</p>
    {changes?.map(({ field, before, after }, index) => <dl className="agent-change" key={index}>
      <dt>{field}</dt><dd><span>before</span> {before === null ? <i>no prior value</i> : before === '' ? <i>empty value</i> : before}</dd>
      <dd><span>after</span> {after === '' ? <i>empty value</i> : after}</dd>
    </dl>)}
    {body !== null && <div className="agent-approval-body"><span>message body</span><p className="agent-exact">{body === '' ? <i>empty value</i> : body}</p></div>}
    <p className="agent-undo">{reversible ? 'reversible.' : 'cannot be undone.'}{undo && <> {undo}</>}</p>
    {state === 'pending' && <div className="agent-actions">
      <Button className="primary" busy={busy} onClick={() => void approvals.decide(approval, 'approve')}>approve once</Button>
      <Button busy={busy} onClick={() => void approvals.decide(approval, 'deny')}>deny</Button>
    </div>}
  </article>
}
