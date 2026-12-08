import { expect, test } from 'bun:test'
import { type Cached, type Field, type FieldEvent, type Hit, passesEscape, type Results, shown, start, step } from '../src/pages/artifactSearch'

const hit = (id: string, name: string): Hit => ({ id, name, path: 'artifacts' })
const page = (hits: Hit[], total = hits.length): Results => ({ hits, total })
const newest = page([hit('n1', 'notes.html'), hit('n2', 'deck.zip')], 443)
const lesson = hit('l1', 'lesson-96141.html')
const index = Array.from({ length: 50 }, (_, at) => hit(`i${at}`, 'index.html'))
const lessons = page([hit('l0', 'lesson-9.html'), lesson])

// Every row starts from `from` (the chosen file, and the query cache) and sends its events; `expect` is what the
// field then shows and which file it would publish. `results`/`fail` events stand for the server's answers.
type Row = { rule: string; from?: Hit; cache?: Record<string, Results>; events: FieldEvent[]; expect: Partial<Seen> }
type Seen = { text: string; selected: string | null; query: string; options: string[]; status: string; empty: string; more: boolean; passesEscape: boolean }

const picked: FieldEvent[] = [{ type: 'open' }, { type: 'type', text: 'lesson-9' }, { type: 'results', query: 'lesson-9', results: lessons }, { type: 'pick', id: 'l1' }]

const rows: Row[] = [
  { rule: 'the newest files load first; nothing to pick before they arrive', events: [{ type: 'open' }],
    expect: { text: '', query: '', options: [], status: 'loading files…' } },
  { rule: 'a pick names the file, settles on the newest list, and keeps the pick among the options',
    cache: { '': newest }, events: picked,
    expect: { text: 'lesson-96141.html', selected: 'l1', query: '', options: ['notes.html', 'deck.zip', 'lesson-96141.html'] } },
  { rule: 'M-A: typing the chosen file\'s exact name searches for it', from: hit('i0', 'index.html'), cache: { '': newest },
    events: [{ type: 'open' }, { type: 'type', text: '' }, { type: 'type', text: 'index.html' }],
    expect: { text: 'index.html', selected: 'i0', query: 'index.html', options: [], status: 'searching…' } },
  { rule: 'M-A: Enter then picks only a match of the typed name', from: hit('i0', 'index.html'), cache: { '': newest },
    events: [{ type: 'open' }, { type: 'type', text: '' }, { type: 'type', text: 'index.html' }, { type: 'pick', id: 'n1' },
      { type: 'results', query: 'index.html', results: page(index, 120) }, { type: 'pick', id: 'i7' }],
    expect: { text: 'index.html', selected: 'i7', query: '' } },
  { rule: 'results belong to their query: late results of an earlier query are not shown', cache: { '': newest },
    events: [{ type: 'type', text: 'les' }, { type: 'type', text: 'lesson-9' }, { type: 'results', query: 'les', results: page([hit('x', 'less.html')]) }],
    expect: { query: 'lesson-9', options: [], status: 'searching…' } },
  { rule: 'Enter picks only from results of the current query (no stale pick while searching)', cache: { '': newest },
    events: [{ type: 'type', text: 'notes' }, { type: 'results', query: 'notes', results: page([hit('n1', 'notes.html')]) },
      { type: 'type', text: 'notes2' }, { type: 'pick', id: 'n1' }],
    expect: { text: 'notes2', selected: null, options: [] } },
  { rule: 'a cached query shows its results at once (no searching flash)', cache: { '': newest, 'lesson-9': lessons },
    events: [{ type: 'type', text: 'lesson-9' }],
    expect: { query: 'lesson-9', options: ['lesson-9.html', 'lesson-96141.html'], status: '2 files match.', empty: '2 files match.' } },
  { rule: 'blur after an edit names the chosen file again', cache: { '': newest },
    events: [...picked, { type: 'open' }, { type: 'type', text: 'zz' }, { type: 'blur' }],
    expect: { text: 'lesson-96141.html', selected: 'l1', query: '', status: 'newest 2 of 443. type a name to narrow.' } },
  { rule: 'blur without a choice empties the field', cache: { '': newest }, events: [{ type: 'type', text: 'zz' }, { type: 'blur' }],
    expect: { text: '', selected: null, query: '' } },
  { rule: 'M-B: Escape with the list open closes it and names the chosen file again', cache: { '': newest },
    events: [...picked, { type: 'open' }, { type: 'type', text: 'x' }, { type: 'escape' }],
    expect: { text: 'lesson-96141.html', selected: 'l1', query: '', passesEscape: true } },
  { rule: 'M-B: Escape with the list closed leaves the field as it is and goes to the dialog', cache: { '': newest },
    events: [...picked, { type: 'escape' }, { type: 'escape' }],
    expect: { text: 'lesson-96141.html', selected: 'l1', passesEscape: true } },
  { rule: 'Escape with the list open and no choice keeps the typed text to edit', cache: { '': newest },
    events: [{ type: 'open' }, { type: 'type', text: 'zz' }, { type: 'escape' }],
    expect: { text: 'zz', selected: null, query: 'zz', passesEscape: true } },
  { rule: 'an open list keeps Escape for itself', cache: { '': newest }, events: [{ type: 'open' }], expect: { passesEscape: false } },
  { rule: 'the × clears the choice and the text', cache: { '': newest }, events: [...picked, { type: 'clear' }],
    expect: { text: '', selected: null, query: '', options: ['notes.html', 'deck.zip'] } },
  { rule: 'a failed query shows its failure, not searching', cache: { '': newest },
    events: [{ type: 'type', text: 'slice-' }, { type: 'fail', query: 'slice-', error: 'request failed (500)' }],
    expect: { text: 'slice-', options: [], status: 'request failed (500)', empty: 'could not load files.' } },
  { rule: 'retry keeps the query and searches again; its results then show', cache: { '': newest },
    events: [{ type: 'type', text: 'slice-' }, { type: 'fail', query: 'slice-', error: 'request failed (500)' }, { type: 'retry' }],
    expect: { text: 'slice-', query: 'slice-', status: 'searching…' } },
  { rule: 'a late failure of an earlier query does not fail the current one', cache: { '': newest, 'lesson-9': lessons },
    events: [{ type: 'type', text: 'slice-' }, { type: 'type', text: 'lesson-9' }, { type: 'fail', query: 'slice-', error: 'request failed (500)' }],
    expect: { status: '2 files match.' } },
  { rule: 'M-C: same-name files beyond the first page offer show more, without a narrowing hint that cannot help', cache: { '': newest },
    events: [{ type: 'type', text: 'index.html' }, { type: 'results', query: 'index.html', results: page(index, 120) }],
    expect: { more: true, status: 'first 50 of 120.' } },
]

function run({ from, cache = {}, events }: Row): Seen {
  const cached: Cached = query => cache[query]
  const field = events.reduce((field: Field, event) => step(field, event, cached), start(from, cached))
  const view = shown(field)
  return { text: field.text, selected: field.selected?.id ?? null, query: field.query, options: view.hits.map(({ name }) => name),
    status: view.status, empty: view.empty, more: view.more, passesEscape: passesEscape(field) }
}

test('artifactSearch: the publish file field keeps text, choice, query and results in agreement', () => {
  const failed = rows.flatMap(row => {
    const seen = run(row)
    const wrong = Object.entries(row.expect).filter(([key, value]) => !Bun.deepEquals(seen[key as keyof Seen], value))
    return wrong.length ? [`${row.rule}: ${wrong.map(([key, value]) => `${key} ${JSON.stringify(seen[key as keyof Seen])} != ${JSON.stringify(value)}`).join('; ')}`] : []
  })
  expect(failed).toEqual([])
})
