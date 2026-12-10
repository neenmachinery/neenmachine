import { useEffect, useEffectEvent, useRef, useState } from 'react'
import type { Table } from './csv'
import type { DiffLine } from './highlight'
import type { Hast, ParseContext } from './markdownParse'

// The page's one door to text.worker.ts. Untrusted text is never parsed, highlighted or laid out on the
// main thread: markdown parses, code highlights, diffs and csv/tsv tables go through here, one at a time, each with `deadline`
// ms once the worker has loaded. Past it, or when the worker fails, the worker is terminated (not just
// ignored), the request gets null (the caller shows plain text) and a fresh worker takes the next one.
// A crafted body (quadratic emphasis or grammar, deep nesting, a huge table) therefore costs at most
// `deadline` of a background thread, never the page. A worker that fails before it loads (its script
// is gone after a deploy, or the network failed) is not started again: every later request gets null.
type Request = { text: string; context: ParseContext } | { code: string; language: string } |
  { diff: string; language?: string } | { table: string; delimiter: string }
type Reply = { value?: unknown }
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
  // Every reply below is null for a timeout or a failure (and for an unknown language): show the text.
  const ask = <T>(request: Request, done: (value: T | null) => void) => send(request, (reply) => done((reply?.value ?? null) as T | null))
  return {
    warm: () => { if (!broken) warm() },
    // The sanitized tree of a markdown body, with its code fences highlighted.
    parse: (text: string, context: ParseContext, done: (tree: Hast | null) => void) => ask({ text, context }, done),
    // highlight.js HTML for `code`.
    highlight: (code: string, language: string, done: (html: string | null) => void) => ask({ code, language }, done),
    // A patch as lines, each highlighted on its own when the language is known.
    diff: (patch: string, language: string | undefined, done: (lines: DiffLine[] | null) => void) => ask({ diff: patch, language }, done),
    // The preview of a csv (`delimiter` ',') or tsv ('\t') file, cut to its cell cap.
    table: (text: string, delimiter: string, done: (table: Table | null) => void) => ask({ table: text, delimiter }, done),
  }
}

// The worker's reply to `ask`, asked again whenever a value in `key` changes: undefined while it works, null
// when the caller shows plain text. Without `ask` there is no request (and the result stays undefined).
export function useTextWorker<T>(ask: ((done: (value: T | null) => void) => () => void) | undefined, ...key: unknown[]) {
  const [reply, setReply] = useState<{ key: unknown[]; value: T | null }>()
  useEffect(() => ask?.((value) => setReply({ key, value })), key)
  return reply && reply.key.length === key.length && reply.key.every((part, n) => Object.is(part, key[n])) ? reply.value : undefined
}

// Keep the last tree while the reply grows. Parse whole snapshots so later GFM rows, list items,
// and link definitions can still change earlier blocks. One request at a time, coalesced between replies.
export function useAgentMarkdown(text: string | undefined, streaming: boolean) {
  const [reply, setReply] = useState<{ text: string; tree: Hast | null }>()
  const nextParseAt = useRef(0)
  const pending = text !== undefined && text !== reply?.text
  const committed = streaming ? undefined : text
  const parseLatest = useEffectEvent(() => {
    if (text === undefined) return
    const snapshot = text
    nextParseAt.current = performance.now() + 90
    return textWorker.parse(snapshot, { agent: true }, (tree) => setReply({ text: snapshot, tree }))
  })
  useEffect(() => {
    if (!pending) return
    // Count worker time toward the cadence; a slow parse must not add another full interval.
    const wait = nextParseAt.current - performance.now()
    if (!streaming || !reply || wait <= 0) return parseLatest()
    let cancel: (() => void) | undefined
    const timer = setTimeout(() => { cancel = parseLatest() }, wait)
    return () => { clearTimeout(timer); cancel?.() }
  }, [pending, committed, streaming, reply])
  return reply?.tree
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
