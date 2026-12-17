import { textWorker, useTextWorker } from './textWorker'

// Text above this size stays plain: highlighting it would take longer than the worker's deadline.
const highlightCap = 200_000

// highlight.js HTML for `code` from the text worker (one request); null before it answers, for an
// unknown language, past the deadline or on a failure: the caller shows plain text.
export function useHighlight(code: string, language: string | undefined) {
  const ask = language && code.length <= highlightCap ? (done: (html: string | null) => void) => textWorker.highlight(code, language, done) : undefined
  return useTextWorker(ask, code, language) ?? null
}

// The highlight.js language name for a file name: its extension, which highlight.js knows as an alias.
// Only the last 100 characters are read, so a long file name costs nothing.
export function languageOf(name: string | null | undefined) {
  if (!name) return undefined
  const base = name.slice(-100).split('/').at(-1)!.toLowerCase()
  return base === 'dockerfile' ? 'dockerfile' : /\.(\w+)$/.exec(base)?.[1]
}

// The worker produces highlight.js spans. Keep their palette scoped to the rendered code.
export const highlightStyle = `hljs [&_.hljs-emphasis]:italic [&_.hljs-strong]:font-semibold`

// One block of code, highlighted when the language is known and the text is not too large.
export function Code({ text, language }: { text: string; language?: string }) {
  const html = useHighlight(text, language)
  return html ? <code className={highlightStyle} dangerouslySetInnerHTML={{ __html: html }} /> : <code>{text}</code>
}
