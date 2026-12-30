// The one owner of turn boundaries in the main thread's transcript. A turn is an input (the operator's message or a
// host event), what the agent did, and its replies; its one details row goes after its last row.
import { type Message, type Step } from './agentApi'
import { hostLine } from './hostEvent'

// The two notices the server writes: the reminder turn's terminal notice (main_thread `main-silent`), which ends its
// turn, and a reply's delivery failure (imessage `DELIVERY_NOTICE`), which belongs to no turn.
const terminal = 'the reminder turn ended without a message; nothing was texted'
const deliveryFailure = (message: Message) => message.role === 'notice' && message.text.startsWith('imessage delivery failed: ')

// `user` is its first input, `host` whether that input is a host event; `of` is the engine turn the server marked its
// rows with, and `ended` is set by the terminal notice in a turn without that mark.
export type Turn = { type: 'turn'; key: string; user?: Message; host: boolean; steps: Step[]; replies: Message[]; of?: string; ended?: boolean }
export type TranscriptRow = { type: 'message'; message: Message } | Turn

// A committed step row as a step; other rows are none.
function stepOf(message: Message): Step | undefined {
  if (message.tool) return { kind: 'tool', id: message.id, tool: message.tool }
  if (message.role !== 'reasoning') return
  const fields = message.reasoning
  return { kind: 'reasoning', id: message.id, reasoning: { id: message.id, text: message.text, summary: !!fields?.provider_summary,
    clipped: !!fields?.clipped, live: false } }
}

// For rows the server did not mark (stored before the mark): whether `message` (not a notice) opens a new turn after
// `turn`. The terminal notice ends its turn, so any row after it opens the next one. A host event (a wake, a reminder, a watcher
// hit) is a boundary before and after it. An operator input joins a run of inputs with nothing between them (a joined
// or steered text). Otherwise steps and replies belong to the turn they follow.
function opens(turn: Turn, message: Message) {
  if (turn.of !== undefined || turn.ended) return true
  if (message.role !== 'user') return false
  return hostLine(message.text) !== null || turn.host || !turn.user || !!turn.steps.length || !!turn.replies.length
}

// Message rows, each turn's details row after its last message. A row marked with its engine turn (`turn`) belongs to
// that turn, whatever its role; a turn is keyed by its first row. A delivery failure, marked or not, is shown where it
// is and belongs to none. An unmarked terminal notice ends its turn, or is a turn of its own when the window starts at
// it. Live steps belong to the running turn: a marked turn is committed, so it has ended;
// an unmarked one runs on unless it ended with a reply or notice. The live reply (`partial`) streams above the running
// turn's details; after an ended or committed turn it opens the next one, keyed by itself.
export function groupTurns(messages: Message[], live: Step[] = [], partial?: Message) {
  const shown: Message[] = []
  const turns: { turn: Turn; after: number }[] = []
  let turn: Turn | undefined
  const begin = (key: string, user?: Message, of?: string): Turn => {
    const next: Turn = { type: 'turn', key: `turn:${key}`, user, host: !!user && hostLine(user.text) !== null, steps: [], replies: [], of }
    turns.push({ turn: next, after: 0 })
    return next
  }
  const place = () => { turns.at(-1)!.after = shown.length }
  for (const message of messages) {
    const step = stepOf(message)
    const user = message.role === 'user' ? message : undefined
    if (deliveryFailure(message)) { shown.push(message); continue }
    if (message.turn) { if (turn?.of !== message.turn) turn = begin(message.id, user, message.turn) }
    else if (message.role === 'notice') {
      shown.push(message)
      if (message.text !== terminal) continue
      if (!turn || turn.of !== undefined || turn.ended) turn = begin(message.id)
      turn.ended = true
      place()
      continue
    }
    else if (!turn || opens(turn, message)) turn = begin(message.id, user)
    if (step) turn.steps.push(step)
    else {
      shown.push(message)
      if (message.role === 'assistant') turn.replies.push(message)
    }
    place()
  }
  const tail = messages.filter((message) => !deliveryFailure(message) && (message.turn || message.role !== 'notice')).at(-1)
  const done = !turn || turn.of !== undefined || turn.ended
  if (live.length) {
    if (done || tail?.role === 'assistant') turn = begin(live[0].id)
    for (const step of live) turn!.steps.push(step)
    place()
  }
  if (partial) {
    if (!live.length && done) turn = begin(partial.id)
    shown.push(partial)
    place()
  }
  const rows: TranscriptRow[] = turns.filter(({ after }) => after === 0).map(({ turn }) => turn)
  shown.forEach((message, index) => {
    rows.push({ type: 'message', message })
    for (const entry of turns) if (entry.after === index + 1) rows.push(entry.turn)
  })
  return { rows, last: turn }
}
