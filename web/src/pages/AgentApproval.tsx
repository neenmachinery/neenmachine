import { useId } from 'react'
import { Button, Note, StatusBadge } from '../ui'
import type { Approval, Decision } from './agentApi'

export type Approvals = { busy: ReadonlySet<string>; decide: (approval: Approval, decision: Decision) => Promise<void> }
const labels: Record<Approval['state'], string> = {
  pending: 'needs approval', approved: 'approved', denied: 'denied', expired: 'expired',
  engine_restarted: 'not run - engine restarted', stale: 'not run - target changed (stale)',
}

export function ApprovalCard({ approval, approvals }: { approval: Approval; approvals: Approvals }) {
  const title = useId()
  const { id, action, target, changes, body, reversible, undo, state } = approval
  const busy = approvals.busy.has(id)
  return <article className="box-border min-w-0 wrap-anywhere text-fg [aside_&]:min-w-[min(100%,20rem)] [aside_&]:flex-[0_1_34rem] [@media(max-width:700px)]:[aside_&]:flex-none [li_&]:mt-[8px]" aria-labelledby={title}>
    <Note tone={state === 'pending' ? 'warn' : 'neutral'} className="my-0! text-[13px]/[20px]!">
      <div className="flex flex-wrap items-baseline gap-x-[12px] gap-y-[6px]"><strong id={title}>{action}</strong><StatusBadge tone={state === 'pending' ? 'warn' : state === 'denied' ? 'bad' : 'neutral'} role="status">{labels[state]}</StatusBadge></div>
      <p className="mx-0 mt-[3px] mb-0 whitespace-pre-wrap wrap-anywhere">{target.label}</p>
      {changes?.map(({ field, before, after }, index) => <dl className="my-[8px] border border-line-soft px-[8px] py-[6px]" key={index}>
        <dt className="font-medium">{field}</dt><dd className="mx-0 mt-px mb-0 whitespace-pre-wrap"><span className="text-[12px]/normal text-muted">before</span> {before === null ? <i>no prior value</i> : before === '' ? <i>empty value</i> : before}</dd>
        <dd className="mx-0 mt-px mb-0 whitespace-pre-wrap"><span className="text-[12px]/normal text-muted">after</span> {after === '' ? <i>empty value</i> : after}</dd>
      </dl>)}
      {body !== null && <div className="my-[8px] border border-line-soft px-[8px] py-[6px]"><span className="text-[12px]/normal text-muted">message body</span><p className="mx-0 mt-[3px] mb-0 whitespace-pre-wrap wrap-anywhere">{body === '' ? <i>empty value</i> : body}</p></div>}
      <p className="my-[6px] whitespace-pre-wrap text-[12px]/normal text-muted">{reversible ? 'reversible.' : 'cannot be undone.'}{undo && <> {undo}</>}</p>
      {state === 'pending' && <div className="flex flex-wrap items-baseline gap-x-[12px] gap-y-[6px]">
        <Button className="primary" busy={busy} onClick={() => void approvals.decide(approval, 'approve')}>approve once</Button>
        <Button busy={busy} onClick={() => void approvals.decide(approval, 'deny')}>deny</Button>
      </div>}
    </Note>
  </article>
}
