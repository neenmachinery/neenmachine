import { once } from '../intentPrefetch'

// The panels that replace the thread under the /agent header, in header order. Their views are a chunk of their own,
// so the thread does not wait for them: the /agent loader imports it for a URL that names a panel, and the page
// imports it once the thread has loaded, so a later open shows the panel at once.
export type Panel = 'improvements' | 'requests' | 'watchers' | 'memory' | 'tools' | 'history'
export const panels: { panel: Panel; label: string }[] = [
  { panel: 'improvements', label: 'improvements' }, { panel: 'requests', label: 'requests' },
  { panel: 'watchers', label: 'watchers' }, { panel: 'memory', label: 'memory' },
  { panel: 'tools', label: 'tools' }, { panel: 'history', label: 'legacy history' }]
// `?history` wins over `?memory`, then `?watchers`, then `?tools`, then `?requests`, then `?improvements`.
export const panelOf = (params: URLSearchParams): Panel | null =>
  (['history', 'memory', 'watchers', 'tools', 'requests', 'improvements'] as const).find((name) => params.has(name)) ?? null

export const loadPanels = once(() => import('./AgentPanel'))
