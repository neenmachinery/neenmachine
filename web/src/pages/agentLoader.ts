import type { LoaderFunctionArgs } from 'react-router'
import { preloadAccounts } from './agentApi'
import { loadPanels, panelOf, panelsHosted } from './agentPanels'

// The /agent route loader, in a module without the page, so main.tsx runs it beside the page chunk. A URL that names a
// panel starts the panel views, and waits for them unless the page is already on screen (a failed import is the page's
// to show); otherwise the header's accounts read starts here instead of after the page chunk.
export async function loadAgent({ request }: LoaderFunctionArgs) {
  if (panelOf(new URL(request.url).searchParams)) {
    const panels = loadPanels().catch(() => {})
    if (!panelsHosted()) await panels
  } else preloadAccounts(request.signal)
  return null
}
