import type { LoaderFunctionArgs } from 'react-router'
import { preloadAccounts } from './agentApi'
import { loadPanels, panelOf } from './agentPanels'

// The /agent route loader, in a module without the page, so main.tsx runs it beside the page chunk. A URL that names a
// panel waits for the panel views too (a failed import is the page's to show); otherwise the header's accounts read
// starts here instead of after the page chunk.
export async function loadAgent({ request }: LoaderFunctionArgs) {
  if (panelOf(new URL(request.url).searchParams)) await loadPanels().catch(() => {})
  else preloadAccounts(request.signal)
  return null
}
