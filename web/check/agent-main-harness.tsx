// NM-248 S4W harness: the dormant main-agent page against the fixture API of `agent-main.mjs`. Not routed.
import { createRoot } from 'react-dom/client'
import { watchInputKind } from '../src/ui'
import { AgentMain } from './agent-main/AgentMain'
import './agent-main/harness.css'

// As `src/main.tsx`: a focus landing after a key press shows the focus ring.
watchInputKind()
createRoot(document.getElementById('root')!).render(<AgentMain />)
