// The syntax highlighter: highlight.js core with common languages only. It runs only in text.worker.ts
// (some grammars are quadratic on crafted text, so it needs the worker's deadline).
import hljs from 'highlight.js/lib/core'
import bash from 'highlight.js/lib/languages/bash'
import css from 'highlight.js/lib/languages/css'
import diff from 'highlight.js/lib/languages/diff'
import dockerfile from 'highlight.js/lib/languages/dockerfile'
import go from 'highlight.js/lib/languages/go'
import ini from 'highlight.js/lib/languages/ini'
import javascript from 'highlight.js/lib/languages/javascript'
import json from 'highlight.js/lib/languages/json'
import markdown from 'highlight.js/lib/languages/markdown'
import python from 'highlight.js/lib/languages/python'
import rust from 'highlight.js/lib/languages/rust'
import sql from 'highlight.js/lib/languages/sql'
import typescript from 'highlight.js/lib/languages/typescript'
import xml from 'highlight.js/lib/languages/xml'
import yaml from 'highlight.js/lib/languages/yaml'

Object.entries({ bash, css, diff, dockerfile, go, ini, javascript, json, markdown, python, rust, sql, typescript, xml, yaml })
  .forEach(([name, language]) => hljs.registerLanguage(name, language))

// Highlighted HTML for `code`, or null for an unknown language. highlight.js escapes the text and adds only
// <span class>.
export function highlight(code: string, language: string): string | null {
  if (!hljs.getLanguage(language)) return null
  return hljs.highlight(code, { language, ignoreIllegals: true }).value
}

// One line of a diff: `kind` tints it; `html` is the highlighted text after the +/- sign (which stays plain).
export type DiffLine = { kind?: 'add' | 'del' | 'hunk'; text: string; html?: string }

// A patch as lines. Each line is highlighted on its own, so no span crosses a line (a comment or string
// across lines loses its color). A final newline (a patch cut at 300 lines ends in one) is not a line.
export function diffLines(patch: string, language?: string): DiffLine[] {
  const known = !!language && !!hljs.getLanguage(language)
  return patch.replace(/\r?\n$/, '').split('\n').map((text): DiffLine => {
    if (text.startsWith('@@')) return { kind: 'hunk', text }
    const kind = text[0] === '+' ? 'add' : text[0] === '-' ? 'del' : undefined
    return { kind, text, html: known && text.length > 1 ? highlight(text.slice(1), language!)! : undefined }
  })
}
