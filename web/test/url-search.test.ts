import { expect, test } from 'bun:test'
import { followUrl, type SearchSync } from '../src/useUrlSearch'

// One step of the search box: a key ("type"), the 250 ms timer writing the box to the URL ("write"),
// a page render of the same location with URL q ("render"), or a render of a new location with URL q
// ("nav": our own write committing or a link; a write commits a little after the timer fires), or Back or Forward ("pop").
type Step = ['type', string] | ['write'] | ['render', string] | ['nav', string] | ['pop', string]

function run(q: string, steps: Step[]) {
  let key = 0
  let state: SearchSync = { box: q, seen: String(key), written: q }
  for (const step of steps) {
    if (step[0] === 'type') state = { ...state, box: step[1] }
    else if (step[0] === 'write') state = { ...state, written: state.box }
    else state = followUrl(state, step[1], String(step[0] === 'render' ? key : ++key), step[0] === 'pop')
  }
  return state.box
}

const cases: [string, string, Step[], string][] = [
  ['a key between the write and its commit stays', '',
    [['type', 'abc'], ['write'], ['type', 'abcd'], ['render', ''], ['nav', 'abc']], 'abcd'],
  ['our own write coming back does not reset the box', '',
    [['type', 'abc'], ['write'], ['nav', 'abc'], ['type', 'abcd'], ['render', 'abc']], 'abcd'],
  ['back to an older q wins', 'deploy',
    [['render', 'deploy'], ['pop', '']], ''],
  ['back to an entry with the same q drops typing not yet written', '',
    [['type', 'theta'], ['render', ''], ['pop', '']], ''],
  ['a link from elsewhere wins over a pending write', 'deploy',
    [['type', 'deploy fix'], ['render', 'deploy'], ['nav', '']], ''],
  ['forward to a q wins', '',
    [['pop', 'deploy']], 'deploy'],
  ['clearing the box empties it and stays empty', 'abc',
    [['type', ''], ['render', 'abc'], ['write'], ['render', 'abc'], ['nav', '']], ''],
  ['rapid typing across several debounce windows keeps every key', '',
    [['type', 'a'], ['write'], ['type', 'ab'], ['render', ''], ['nav', 'a'],
      ['type', 'abc'], ['write'], ['type', 'abcd'], ['render', 'a'], ['nav', 'abc'],
      ['type', 'abcde'], ['write'], ['type', 'abcdef'], ['render', 'abc'], ['type', 'abcdefg'], ['nav', 'abcde']], 'abcdefg'],
  ['a link to the same q during our in-flight write wins', '',
    [['type', 'abc'], ['write'], ['nav', '']], ''],
]

for (const [name, q, steps, box] of cases) {
  test(`followUrl: ${name}`, () => expect(run(q, steps)).toBe(box))
}
