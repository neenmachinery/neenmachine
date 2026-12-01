import { highlight } from './highlight'
import { parseMarkdown } from './markdownParse'

// The one worker entry for untrusted text (see textWorker.ts, its only caller). Binding rule: "untrusted
// text is never parsed, highlighted or laid out on the main thread; all of it goes through one worker
// entry with a deadline, and on timeout the worker is terminated (not just ignored) and the body shows
// as plain text." Requests run one at a time:
// - { id, text, repo } -> { id, tree }: a markdown body (fences highlighted); a throw (a stack overflow on
//   deep nesting) answers without a tree.
// - { id, code, language, lines } -> { id, html }: code; null for an unknown language.
type Request = { id: number; text: string; repo?: string } | { id: number; code: string; language: string; lines?: boolean }

onmessage = ({ data }: MessageEvent<Request>) => {
  if ('code' in data) {
    postMessage({ id: data.id, html: highlight(data.code, data.language, data.lines) })
    return
  }
  let tree
  try {
    tree = parseMarkdown(data.text, data.repo)
  } catch { /* the reply has no tree */ }
  postMessage({ id: data.id, tree })
}

postMessage({ id: 0 }) // Loaded: the page starts each request's deadline from here.
