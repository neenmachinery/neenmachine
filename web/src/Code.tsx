import { useEffect, useState } from 'react'
import { textWorker } from './textWorker'

// Text above this size stays plain: highlighting it would take longer than the worker's deadline.
const highlightCap = 200_000

// highlight.js HTML for `code` from the text worker (one request); null before it answers, for an
// unknown language, past the deadline or on a failure: the caller shows plain text.
export function useHighlight(code: string, language: string | undefined, lines = false) {
  const [done, setDone] = useState<{ code: string; language: string; html: string | null }>()
  useEffect(() => {
    if (!language || code.length > highlightCap) return
    return textWorker.highlight(code, language, lines, (html) => setDone({ code, language, html }))
  }, [code, language, lines])
  return done && done.code === code && done.language === language ? done.html : null
}

// The highlight.js language name for a file name: its extension, which highlight.js knows as an alias.
export function languageOf(name: string | null | undefined) {
  if (!name) return undefined
  const base = name.split('/').at(-1)!.toLowerCase()
  return base === 'dockerfile' ? 'dockerfile' : /\.(\w+)$/.exec(base)?.[1]
}

// One block of code, highlighted when the language is known and the text is not too large.
export function Code({ text, language }: { text: string; language?: string }) {
  const html = useHighlight(text, language)
  return html ? <code className="hljs" dangerouslySetInnerHTML={{ __html: html }} /> : <code>{text}</code>
}
