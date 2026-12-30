import { expect, test } from 'bun:test'
import { type Message } from '../src/pages/agentApi'
import { groupTurns } from '../src/pages/agentTurns'

const row = (id: string, role: Message['role'], text = id): Message => ({ id, role, text, delivery_id: null, state: null, tool: null })
const user = (id: string) => row(id, 'user')
const reply = (id: string) => row(id, 'assistant')
const step = (id: string): Message => ({ ...row(id, 'tool', ''), tool: { call_id: id, name: 'bash', status: 'done' } })
const notice = (id: string) => row(id, 'notice')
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
]

for (const [name, messages, expected, partial] of table) test(name, () => {
  const { rows } = groupTurns(messages, [], partial)
  expect(rows.map((item) => item.type === 'message' ? item.message.id
    : `[${item.key} host=${item.host}: ${item.steps.map((s) => s.id).join(',')} | ${item.replies.map((r) => r.id).join(',')}]`)).toEqual(expected)
})
