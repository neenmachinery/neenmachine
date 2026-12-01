import { previewTable } from './csv'
import { diffLines, highlight } from './highlight'
import { type ParseContext, parseMarkdown } from './markdownParse'

// The one worker entry for untrusted text (see textWorker.ts, its only caller). Binding rule: "untrusted
// text is never parsed, highlighted or laid out on the main thread; all of it goes through one worker
// entry with a deadline, and on timeout the worker is terminated (not just ignored) and the body shows
// as plain text."
// And: "on the main thread, the only check on untrusted text is its length (O(1)). Detecting diagram
// types, splitting, regex, and parsing all happen in the worker entry."
// Requests run one at a time; each reply is { id, value }:
// - { text, context } -> the sanitized markdown tree (fences highlighted, links, images and diagrams
//   decided); a throw (a stack overflow on deep nesting) answers without a value.
// - { code, language } -> highlight.js HTML; null for an unknown language.
// - { diff, language } -> the patch as lines, each highlighted on its own.
// - { table, delimiter } -> a csv/tsv preview table, cut to its cell cap.
type Request = { id: number } & ({ text: string; context: ParseContext } | { code: string; language: string } |
  { diff: string; language?: string } | { table: string; delimiter: string })

const answer = (data: Request) => {
  if ('code' in data) return highlight(data.code, data.language)
  if ('diff' in data) return diffLines(data.diff, data.language)
  if ('table' in data) return previewTable(data.table, data.delimiter)
  return parseMarkdown(data.text, data.context)
}

onmessage = ({ data }: MessageEvent<Request>) => {
  let value
  try {
    value = answer(data)
  } catch { /* the reply has no value */ }
  postMessage({ id: data.id, value })
}

postMessage({ id: 0 }) // Loaded: the page starts each request's deadline from here.
