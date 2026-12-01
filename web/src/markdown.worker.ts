import { parseMarkdown } from './markdownParse'

// One parse at a time for Markdown.tsx: { id, text, repo } in, { id, tree } out. A parse that throws
// (a stack overflow on deep nesting) answers without a tree, and the page shows the text.
onmessage = ({ data }: MessageEvent<{ id: number; text: string; repo?: string }>) => {
  let tree
  try {
    tree = parseMarkdown(data.text, data.repo)
  } catch { /* the reply has no tree */ }
  postMessage({ id: data.id, tree })
}

postMessage({ id: 0 }) // Loaded: the page starts each parse's deadline from here.
