import { useEffect } from 'react'
import type { Hast } from './markdownParse'

// The page's one door to text.worker.ts. Untrusted text is never parsed, highlighted or laid out on the
// main thread: markdown parses and code highlights go through here, one at a time, each with `deadline`
// ms once the worker has loaded. Past it, or when the worker fails, the worker is terminated (not just
// ignored), the request gets null (the caller shows plain text) and a fresh worker takes the next one.
// A crafted body (quadratic emphasis or grammar, deep nesting, a huge table) therefore costs at most
// `deadline` of a background thread, never the page. A worker that fails before it loads (its script
// is gone after a deploy, or the network failed) is not started again: every later request gets null.
type Request = { text: string; repo?: string } | { code: string; language: string; lines?: boolean }
type Reply = { tree?: Hast; html?: string | null }
type Job = { id: number; request: Request; done: (reply: Reply | null) => void }

export function createTextWorker(start: () => Worker, deadline = 1000) {
  let worker: Worker | undefined
  let ready = false
  let broken = false
  let current: (Job & { timer?: ReturnType<typeof setTimeout> }) | undefined
  const queue: Job[] = []
  let ids = 0
  const settle = (reply: Reply | null) => {
    const job = current!
    clearTimeout(job.timer)
    current = undefined
    job.done(reply)
    next()
  }
  const fail = () => {
    worker?.terminate()
    worker = undefined
    if (!ready) broken = true
    if (current) settle(null)
  }
  // The clock starts when the worker has loaded, so a slow network on the first request is not a timeout.
  const time = () => { if (current && ready) current.timer ??= setTimeout(fail, deadline) }
  const warm = () => {
    if (worker) return worker
    worker = start()
    ready = false
    worker.onmessage = ({ data }: MessageEvent<Reply & { id: number }>) => {
      if (data.id === 0) { ready = true; time() } else if (data.id === current?.id) settle(data)
    }
    worker.onerror = fail
    return worker
  }
  const next = () => {
    if (current || queue.length === 0) return
    current = queue.shift()!
    if (broken) return settle(null)
    warm().postMessage({ id: current.id, ...current.request })
    time()
  }
  // Returns a cancel function: a queued request drops; a running request's reply is ignored.
  const send = (request: Request, done: Job['done']) => {
    const job: Job = { id: ++ids, request, done }
    queue.push(job)
    next()
    return () => {
      if (queue.includes(job)) queue.splice(queue.indexOf(job), 1)
      else if (current?.id === job.id) current.done = () => {}
    }
  }
  return {
    warm: () => { if (!broken) warm() },
    // The sanitized tree of a markdown body, with its code fences highlighted; null: show the text.
    parse: (text: string, repo: string | undefined, done: (tree: Hast | null) => void) =>
      send({ text, repo }, (reply) => done(reply?.tree ?? null)),
    // highlight.js HTML for `code`; null for an unknown language, a timeout or a failure: show the text.
    // With `lines`, each line is highlighted on its own (for diffs), so the HTML splits at '\n'.
    highlight: (code: string, language: string, lines: boolean, done: (html: string | null) => void) =>
      send({ code, language, lines }, (reply) => done(reply?.html ?? null)),
  }
}

// One worker for the page, kept for the life of the tab: only the first request pays its start.
export const textWorker = createTextWorker(() => new Worker(new URL('./text.worker.ts', import.meta.url), { type: 'module' }))

// Pages with a detail panel start the worker while the browser is idle, so the first panel opens at once.
export function usePrefetchTextWorker() {
  useEffect(() => {
    const idle = window.requestIdleCallback ?? ((run: () => void) => setTimeout(run, 1)) // Safari has none.
    idle(() => textWorker.warm())
  }, [])
}
