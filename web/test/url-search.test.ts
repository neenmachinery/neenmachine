import { expect, test } from 'bun:test'
import { followUrl, type SearchSync } from '../src/useUrlSearch'

// One step of the search box: a key ("type"), the 250 ms timer writing the box to the URL ("write"),
// or a page render with the URL q at that moment ("render"; a write commits a little after the timer fires).
type Step = ['type', string] | ['write'] | ['render', string]

function run(q: string, steps: Step[]) {
  let state: SearchSync = { box: q, seen: q, written: q }
  for (const step of steps) {
    if (step[0] === 'type') state = { ...state, box: step[1] }
    else if (step[0] === 'write') state = { ...state, written: state.box }
    else state = followUrl(state, step[1])
  }
  return state.box
}

const cases: [string, string, Step[], string][] = [
  ['a key between the write and its commit stays', '',
    [['type', 'abc'], ['write'], ['type', 'abcd'], ['render', ''], ['render', 'abc']], 'abcd'],
  ['our own write coming back does not reset the box', '',
    [['type', 'abc'], ['write'], ['render', 'abc'], ['type', 'abcd'], ['render', 'abc']], 'abcd'],
  ['back to an older q wins', 'deploy',
    [['render', 'deploy'], ['render', '']], ''],
  ['a link from elsewhere wins over a pending write', 'deploy',
    [['type', 'deploy fix'], ['render', 'deploy'], ['render', '']], ''],
  ['forward to a q wins', '',
    [['render', 'deploy']], 'deploy'],
  ['clearing the box empties it and stays empty', 'abc',
    [['type', ''], ['render', 'abc'], ['write'], ['render', 'abc'], ['render', '']], ''],
  ['rapid typing across several debounce windows keeps every key', '',
    [['type', 'a'], ['write'], ['type', 'ab'], ['render', ''], ['render', 'a'],
      ['type', 'abc'], ['write'], ['type', 'abcd'], ['render', 'a'], ['render', 'abc'],
      ['type', 'abcde'], ['write'], ['type', 'abcdef'], ['render', 'abc'], ['type', 'abcdefg'], ['render', 'abcde']], 'abcdefg'],
]

for (const [name, q, steps, box] of cases) {
  test(`followUrl: ${name}`, () => expect(run(q, steps)).toBe(box))
}
