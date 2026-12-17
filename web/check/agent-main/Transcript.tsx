// One seam to the unchanged legacy transcript. AgentTranscript takes the legacy thread and delivery owners; it reads only
// the fields picked here. S4B narrows its props to this view and deletes the cast.
import { type Approvals } from '../../src/pages/AgentApproval'
import type { Approval, Conversation, Tool } from '../../src/pages/agentApi'
import { AgentTranscript } from '../../src/pages/AgentTranscript'

type Props = Parameters<typeof AgentTranscript>[0]
export type TranscriptView = Pick<Props['thread'], 'messages' | 'tools' | 'partial' | 'running' | 'connectionIssue'> & {
  conversation?: Conversation
}

export function Transcript({ view, sending, approvals, cardFor }: {
  view: TranscriptView; sending: boolean; approvals: Approvals; cardFor: (tool: Tool) => Approval | undefined
}) {
  const draft = { pendingDelivery: undefined, sending } satisfies Pick<Props['draft'], 'pendingDelivery' | 'sending'>
  return <AgentTranscript thread={view as unknown as Props['thread']} draft={draft as unknown as Props['draft']}
    approvals={approvals} cardFor={cardFor} />
}

export const noCard = (): Approval | undefined => undefined
