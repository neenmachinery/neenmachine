import { expect, test } from 'bun:test'
import { parseCsv } from '../src/csv'

test('parseCsv handles quotes, escaped quotes, line breaks and the row cap', () => {
  expect(parseCsv('a,b\r\n1,"x, y"\n2,"say ""hi"""\n', 10)).toEqual([['a', 'b'], ['1', 'x, y'], ['2', 'say "hi"']])
  expect(parseCsv('a,"two\nlines",c', 10)).toEqual([['a', 'two\nlines', 'c']])
  expect(parseCsv('a,\n,b', 10)).toEqual([['a', ''], ['', 'b']])
  expect(parseCsv('1\n2\n3\n4', 2)).toEqual([['1'], ['2']])
})
