// The one owner of turn boundaries in the main thread's transcript. A turn is an input (the operator's message or a
// host event), what the agent did, and its replies; its one details row goes after its last row.
import { type Message, type Step } from './agentApi'
import { hostLine } from './hostEvent'

// `user` is its first input, `host` whether that input is a host event; `ended` is set by a notice.
export type Turn = { type: 'turn'; key: string; user?: Message; host: boolean; steps: Step[]; replies: Message[]; ended?: boolean }
export type TranscriptRow = { type: 'message'; message: Message } | Turn

// A committed step row as a step; other rows are none.
function stepOf(message: Message): Step | undefined {
  if (message.tool) return { kind: 'tool', id: message.id, tool: message.tool }
  if (message.role !== 'reasoning') return
  const fields = message.reasoning
  return { kind: 'reasoning', id: message.id, reasoning: { id: message.id, text: message.text, summary: !!fields?.provider_summary,
    clipped: !!fields?.clipped, live: false } }
}

// Whether `message` (not a notice) opens a new turn after `turn`. A notice ends its turn, so any row after it opens the
// next one. A host event (a wake, a reminder, a watcher hit) is a boundary before and after it. An operator input
// joins a run of inputs with nothing between them: the server projects a joined or steered text right after its head,
// and no committed field tells it apart from a turn that did nothing. Otherwise steps and replies belong to the turn
// they follow.
function opens(turn: Turn, message: Message) {
  if (turn.ended) return true
  if (message.role !== 'user') return false
  return hostLine(message.text) !== null || turn.host || !turn.user || !!turn.steps.length || !!turn.replies.length
}

// Message rows, each turn's details row after its last message. A turn is keyed by its input, else (the window starts
// inside a turn, a wake replied without one, or its input is not committed yet) by its first step or reply. Live steps
// belong to the running turn: the last one, unless it already ended with a reply or notice (the running turn's message
// commits with its steps at the end). The live reply (`partial`) streams above the running turn's details; after a
// notice it opens the next turn, keyed by itself.
export function groupTurns(messages: Message[], live: Step[] = [], partial?: Message) {
  const shown: Message[] = []
  const turns: { turn: Turn; after: number }[] = []
  let turn: Turn | undefined
  const begin = (key: string, user?: Message): Turn => {
    const next: Turn = { type: 'turn', key: `turn:${key}`, user, host: !!user && hostLine(user.text) !== null, steps: [], replies: [] }
    turns.push({ turn: next, after: 0 })
    return next
  }
  for (const message of messages) {
    const step = stepOf(message)
    if (message.role !== 'notice' && (!turn || opens(turn, message))) turn = begin(message.id, message.role === 'user' ? message : undefined)
    if (step) turn!.steps.push(step)
    else {
      shown.push(message)
      if (message.role === 'assistant') turn!.replies.push(message)
      else if (message.role === 'notice' && turn) turn.ended = true
    }
    if (turn) turns.at(-1)!.after = shown.length
  }
  const tail = messages.at(-1)
  if (live.length && (!turn || tail?.role === 'assistant' || tail?.role === 'notice')) turn = begin(live[0].id)
  for (const step of live) turn!.steps.push(step)
  if (partial && (!turn || turn.ended)) turn = begin(partial.id)
  if (partial) shown.push(partial)
  const last = turns.at(-1)
  if (last) last.after = shown.length
  const rows: TranscriptRow[] = turns.filter(({ after }) => after === 0).map(({ turn }) => turn)
  shown.forEach((message, index) => {
    rows.push({ type: 'message', message })
    for (const entry of turns) if (entry.after === index + 1) rows.push(entry.turn)
  })
  return { rows, last: turn }
}
