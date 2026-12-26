import { createContext, useContext, useEffect } from 'react'
import { once } from '../intentPrefetch'

// The panels that replace the thread under the /agent header, in header order. Their views are a chunk of their own,
// so the thread does not wait for them: the /agent loader imports it for a URL that names a panel, and the page
// imports it once the thread has loaded, so a later open usually shows the panel at once.
export type Panel = 'improvements' | 'requests' | 'watchers' | 'memory' | 'tools' | 'history'
export const panels: { panel: Panel; label: string }[] = [
  { panel: 'improvements', label: 'improvements' }, { panel: 'requests', label: 'requests' },
  { panel: 'watchers', label: 'watchers' }, { panel: 'memory', label: 'memory' },
  { panel: 'tools', label: 'tools' }, { panel: 'history', label: 'legacy history' }]
// `?history` wins over `?memory`, then `?watchers`, then `?tools`, then `?requests`, then `?improvements`.
export const panelOf = (params: URLSearchParams): Panel | null =>
  (['history', 'memory', 'watchers', 'tools', 'requests', 'improvements'] as const).find((name) => params.has(name)) ?? null

export const loadPanels = once(() => import('./AgentPanel'))

// Whether a panel view takes focus as it mounts. Views that arrive late, after the reader moved focus away from the
// panel's loading line, do not (main's `PanelView` provides it).
export const PanelLanding = createContext<() => boolean>(() => true)
export function usePanelLanding(land: () => void) {
  const lands = useContext(PanelLanding)
  useEffect(() => { if (lands()) land() }, [])
}

// Whether the full /agent page is on screen. A hop within it does not wait for the panel views: the page shows the
// panel's loading line at once. A cold load or a hop from another route waits, so the panel shows in one step.
let hosts = 0
export function hostPanels() {
  hosts++
  return () => { hosts-- }
}
export const panelsHosted = () => hosts > 0

export type MemoryView = 'saved' | 'people' | 'pipeline'
export function parseMemoryView(params: URLSearchParams): MemoryView {
  const requested = params.get('memory')
  const viewParam = params.get('view')
  if (requested === 'people' || viewParam === 'people') return 'people'
  if (requested === 'pipeline' || requested === 'log' || requested === 'prompt' || viewParam === 'pipeline') return 'pipeline'
  return 'saved'
}
