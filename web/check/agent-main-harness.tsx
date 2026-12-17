// NM-248 S4W harness: the dormant main-agent page against the fixture API of `agent-main.mjs`. Not routed.
import { createRoot } from 'react-dom/client'
import { AgentMain } from './agent-main/AgentMain'
import './agent-main/harness.css'

createRoot(document.getElementById('root')!).render(<AgentMain />)
