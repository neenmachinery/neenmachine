import { useNavigate } from 'react-router'
import { Button, PageHeader } from '../ui'
import { useUrlParams } from '../urlParams'
import { parseMemoryView } from './agentPanels'

// The memory panel owns the page header, so it shows the same header while the panel views still load.
export function AgentMemoryHeader() {
  const navigate = useNavigate()
  const view = parseMemoryView(useUrlParams())
  return <>
    <title>{view === 'people' ? 'people · memory · main agent · neenmachine' : 'memory · main agent · neenmachine'}</title>
    <div className="mb-2 shrink-0 max-[700px]:px-gutter">
      <PageHeader title="memory" description="what the agent saves about you on this host."
        action={<Button className="max-[700px]:min-h-target-coarse" onClick={() => navigate('/agent')}>back to main agent</Button>} />
    </div>
  </>
}
