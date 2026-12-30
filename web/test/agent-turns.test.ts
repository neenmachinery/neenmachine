import { expect, test } from 'bun:test'
import { type Message } from '../src/pages/agentApi'
import { groupTurns } from '../src/pages/agentTurns'

const row = (id: string, role: Message['role'], text = id): Message => ({ id, role, text, delivery_id: null, state: null, tool: null })
const user = (id: string) => row(id, 'user')
const reply = (id: string) => row(id, 'assistant')
const step = (id: string): Message => ({ ...row(id, 'tool', ''), tool: { call_id: id, name: 'bash', status: 'done' } })
// The two notices the server writes (main_thread `main-silent`, imessage `DELIVERY_NOTICE`): the reminder turn's
// terminal notice, and a delivery failure that belongs to no turn.
const notice = (id: string) => row(id, 'notice', 'the reminder turn ended without a message; nothing was texted')
const delivery = (id: string) => row(id, 'notice', 'imessage delivery failed: fixture')
// A row the server marked with its engine turn.
const of = (turn: string, message: Message): Message => ({ ...message, turn })
const reminder = (id: string) => row(id, 'user', `host event host_notice: ${JSON.stringify({ kind: 'host_notice', payload: { event_id: 'e1' } })}`)

// Each case: the rows in order, the rendered order with each turn's details as `[key: steps | replies]`, then the
// streaming reply, if any.
const table: [string, Message[], string[], Message?][] = [
  ['plain turns', [user('u1'), step('s1'), reply('a1'), user('u2'), reply('a2')],
    ['u1', 'a1', '[turn:u1 host=false: s1 | a1]', 'u2', 'a2', '[turn:u2 host=false:  | a2]']],
  ['joined texts share one turn', [user('u1'), user('u2'), step('s1'), reply('a1')],
    ['u1', 'u2', 'a1', '[turn:u1 host=false: s1 | a1]']],
  // main_thread projects a steered text right after its head, as it does a joined one.
  ['a steered text shares its head\'s turn', [user('u1'), user('steer'), step('s1'), step('s2'), reply('a1'), reply('a2')],
    ['u1', 'steer', 'a1', 'a2', '[turn:u1 host=false: s1,s2 | a1,a2]']],
  ['a wake reply with no input keeps its turn', [reply('w1')],
    ['w1', '[turn:w1 host=false:  | w1]']],
  ['a silent text turn, then the host reminder and its reply', [user('u1'), reminder('h1'), reply('a1')],
    ['u1', '[turn:u1 host=false:  | ]', 'h1', 'a1', '[turn:h1 host=true:  | a1]']],
  ['a host event is a boundary after it too', [reminder('h1'), user('u1'), reply('a1')],
    ['h1', '[turn:h1 host=true:  | ]', 'u1', 'a1', '[turn:u1 host=false:  | a1]']],
  // A notice ends its turn: whatever comes next, input or not, is the next turn's.
  ['a terminal notice, then a wake reply with no input', [reminder('h1'), notice('n1'), reply('w1')],
    ['h1', 'n1', '[turn:h1 host=true:  | ]', 'w1', '[turn:w1 host=false:  | w1]']],
  ['a terminal notice, then a streaming wake reply', [reminder('h1'), notice('n1')],
    ['h1', 'n1', '[turn:h1 host=true:  | ]', 'w1', '[turn:w1 host=false:  | ]'], reply('w1')],
  ['a terminal notice, then a wake\'s step and reply', [reminder('h1'), notice('n1'), step('s1'), reply('w1')],
    ['h1', 'n1', '[turn:h1 host=true:  | ]', 'w1', '[turn:s1 host=false: s1 | w1]']],
  // Marked rows: the server's turn is the boundary, whatever the rows look like.
  ['two reply-only wakes are two turns', [of('t1', reply('w1')), of('t2', reply('w2'))],
    ['w1', '[turn:w1 host=false:  | w1]', 'w2', '[turn:w2 host=false:  | w2]']],
  ['one wake with two replies is one turn', [of('t1', reply('w1')), of('t1', reply('w2'))],
    ['w1', 'w2', '[turn:w1 host=false:  | w1,w2]']],
  ['a delivery failure after a committed turn leaves it as it was', [of('e1', user('u1')), of('e1', step('s1')), of('e1', reply('a1')), delivery('n1')],
    ['u1', 'a1', '[turn:u1 host=false: s1 | a1]', 'n1']],
  ['a window that starts at a turn\'s terminal notice keeps that turn', [of('h1', notice('n1')), of('t2', reply('w1'))],
    ['n1', '[turn:n1 host=false:  | ]', 'w1', '[turn:w1 host=false:  | w1]']],
  // Rows stored before the mark (review-589-r7 projection probe): a delivery failure is never a turn's end, marked
  // or not; the reminder's terminal notice ends its turn, or starts one when the window starts at it.
  ['an unmarked delivery failure leaves the turn before it as it was', [reply('w1'), delivery('d1'), of('t2', reply('w2'))],
    ['w1', '[turn:w1 host=false:  | w1]', 'd1', 'w2', '[turn:w2 host=false:  | w2]']],
  ['a marked delivery failure leaves the turn before it as it was', [of('t1', reply('w1')), of('t1', delivery('d1')), of('t2', reply('w2'))],
    ['w1', '[turn:w1 host=false:  | w1]', 'd1', 'w2', '[turn:w2 host=false:  | w2]']],
  ['an unmarked delivery failure inside a turn does not end it', [user('u1'), delivery('d1'), reply('a1')],
    ['u1', 'd1', 'a1', '[turn:u1 host=false:  | a1]']],
  ['a window that starts at an unmarked terminal notice keeps its turn', [notice('n1'), of('t2', reply('w1'))],
    ['n1', '[turn:n1 host=false:  | ]', 'w1', '[turn:w1 host=false:  | w1]']],
]

for (const [name, messages, expected, partial] of table) test(name, () => {
  const { rows } = groupTurns(messages, [], partial)
  expect(rows.map((item) => item.type === 'message' ? item.message.id
    : `[${item.key} host=${item.host}: ${item.steps.map((s) => s.id).join(',')} | ${item.replies.map((r) => r.id).join(',')}]`)).toEqual(expected)
})
