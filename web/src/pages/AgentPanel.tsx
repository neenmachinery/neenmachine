import { AgentHistory } from './AgentHistory'
import { AgentImprovements } from './AgentImprovements'
import { AgentMemory } from './AgentMemory'
import { type Panel } from './agentPanels'
import { AgentRequests } from './AgentRequests'
import { AgentTools } from './AgentTools'
import { AgentWatchers } from './AgentWatchers'

export function AgentPanel({ panel, onClose }: { panel: Panel; onClose: () => void }) {
  return panel === 'history' ? <AgentHistory onClose={onClose} /> : panel === 'memory' ? <AgentMemory onClose={onClose} />
    : panel === 'watchers' ? <AgentWatchers onClose={onClose} /> : panel === 'tools' ? <AgentTools onClose={onClose} />
    : panel === 'requests' ? <AgentRequests onClose={onClose} /> : <AgentImprovements onClose={onClose} />
}
