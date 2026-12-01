import { useEffect, useState } from 'react'

type Highlighter = typeof import('./highlight')
let loading: Promise<Highlighter> | undefined
let loaded: Highlighter | undefined

// Text above this size stays plain: highlighting it would block the page.
export const highlightCap = 200_000

// The lazy highlighter once it has loaded, when `wanted`; undefined before that or if it fails to load.
export function useHighlighter(wanted: boolean) {
  const [module, setModule] = useState(loaded)
  useEffect(() => {
    if (!wanted || module) return
    let live = true
    loading ??= import('./highlight')
    loading.then((found) => {
      loaded = found
      if (live) setModule(found)
    }, () => { /* The text stays plain. */ })
    return () => { live = false }
  }, [wanted, module])
  return wanted ? module : undefined
}

// The highlight.js language name for a file name: its extension, which highlight.js knows as an alias.
export function languageOf(name: string | null | undefined) {
  if (!name) return undefined
  const base = name.split('/').at(-1)!.toLowerCase()
  return base === 'dockerfile' ? 'dockerfile' : /\.(\w+)$/.exec(base)?.[1]
}

// One block of code, highlighted when the language is known and the text is not too large.
export function Code({ text, language }: { text: string; language?: string }) {
  const highlighter = useHighlighter(!!language && text.length <= highlightCap)
  const html = language && highlighter?.highlight(text, language)
  return html ? <code className="hljs" dangerouslySetInnerHTML={{ __html: html }} /> : <code>{text}</code>
}
