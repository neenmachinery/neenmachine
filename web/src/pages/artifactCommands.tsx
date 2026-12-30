import type { ReactNode } from 'react'
import { CodeBlock } from '../Markdown'
import { Button } from '../ui'
import { notice } from '../notice'
import { api } from './artifactsApi'

// API details in the page's own words, keyed by the exact detail; others are shown lowercased.
const copy = new Map([
  ['A folder with that name already exists here', 'a folder with that name is already here.'],
  ['Items deleted earlier are inside it', 'it holds items deleted earlier. restore or delete those first.'],
  ['Not in Trash', 'already restored or deleted.'],
])
const nameRule = 'Use 1–100 characters without slashes, controls, or surrounding whitespace; not . or ..'

// The API error detail when there is one, else the status.
export function errorText(status: number, body: string) {
  try {
    const detail = JSON.parse(body).detail
    if (typeof detail === 'string' && detail) {
      if (status === 422 && detail.endsWith(nameRule)) return 'use 1–100 characters: no slashes, no leading or trailing spaces, not . or ..'
      return copy.get(detail) ?? detail.charAt(0).toLowerCase() + detail.slice(1)
    }
  } catch {}
  return `request failed (${status})`
}

export const unreachable = 'cannot reach the artifacts service. check the connection and try again.'
export const failure = (error: unknown) => (error instanceof TypeError ? unreachable : (error as Error).message)

export class ArtifactRefusal extends Error {
  constructor(readonly status: number, message: string) { super(message) }
}

// A failed response as the API's detail text, with its status.
export async function refusal(response: Response) {
  return new ArtifactRefusal(response.status, errorText(response.status, await response.text().catch(() => '')))
}

// Send a JSON mutation; throw the API's detail text when it fails.
export async function mutate(method: string, path: string, body?: object | FormData, init?: RequestInit) {
  const response = await fetch(`${api}${path}`, {
    method, ...init, ...(body instanceof FormData ? { body } : body && { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }),
  })
  if (!response.ok) throw await refusal(response)
  return response.status === 204 ? null : response.json()
}

// One POSIX shell word: single quotes, each embedded quote as '\''.
export const shellQuote = (text: string) => `'${text.replaceAll("'", `'\\''`)}'`

// Copy text; the note says whether it worked.
export async function copyText(text: string, failed = 'cannot copy here. select the text and copy it.') {
  try {
    await navigator.clipboard.writeText(text)
    notice.success('copied.')
  } catch {
    notice.error(failed)
  }
}

// `name`: an accessible name when several buttons on a page copy the same kind of text (it starts with the visible label).
export function CopyButton({ text, label = 'copy', name, className = 'ghost copy px-1.5 text-(length:--text-2xs) pointer-coarse:px-3 pointer-coarse:text-(length:--text-base)', id }: { text: string; label?: string; name?: string; className?: string; id?: string }) {
  return <Button id={id} aria-label={name} className={className} onClick={event => { event.currentTarget.focus({ preventScroll: true }); void copyText(text) }}>{label}</Button>
}

// Upload and download recipes use the same terminal surface and keep the literal copy text.
export function CurlRecipe({ copy, children, copyId }: { copy: string; children: ReactNode; copyId?: string }) {
  return <>
    <div className="mt-1.5 border border-code-line bg-code-bar px-3 py-1.5 text-(length:--text-2xs) text-code-fg">terminal</div>
    <CodeBlock label="curl command" className="border-t-0 select-all [&_var]:text-code-prompt"><code>{children}</code></CodeBlock>
    <CopyButton id={copyId} className="ghost copy mt-1" text={copy} />
  </>
}
