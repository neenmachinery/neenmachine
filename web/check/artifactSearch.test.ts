import { expect, test } from 'bun:test'
import { type Cached, type Field, type FieldEvent, type Hit, kept, key, type Results, shown, start, step } from '../src/pages/artifactSearch'

const hit = (id: string, name: string): Hit => ({ id, name, path: 'artifacts' })
const page = (hits: Hit[], total = hits.length): Results => ({ hits, total })
const newest = page([hit('n1', 'notes.html'), hit('n2', 'deck.zip')], 443)
const lesson = hit('l1', 'lesson-96141.html')
const index = Array.from({ length: 50 }, (_, at) => hit(`i${at}`, 'index.html'))
const lessons = page([hit('l0', 'lesson-9.html'), lesson])

// Every row starts from `from` (the chosen file, and the query cache) and sends its events; `expect` is what the
// field then shows, what Enter (with a highlighted row when the list has one) and Escape do, and the draft it keeps.
// `results`/`fail` events stand for the server's answers.
type Row = { rule: string; from?: Hit; cache?: Record<string, Results>; events: FieldEvent[]; expect: Partial<Seen> }
type Seen = { text: string; selected: string | null; query: string; options: string[]; status: string; more: boolean; moreError?: string; enter: Key; escape: Key; source: string | null; ready: boolean }
type Key = ReturnType<typeof key>

const picked: FieldEvent[] = [{ type: 'open' }, { type: 'type', text: 'lesson-9' }, { type: 'results', query: 'lesson-9', results: lessons }, { type: 'pick', id: 'l1' }, { type: 'close' }]
const report = page(Array.from({ length: 50 }, (_, at) => hit(`r${at}`, `report-${at}.html`)), 59)

const rows: Row[] = [
  { rule: 'the newest files load first; nothing to pick before they arrive', events: [{ type: 'open' }],
    expect: { text: '', query: '', options: [], status: 'loading files…' } },
  { rule: 'a pick names the file, settles on the newest list, and keeps the pick among the options',
    cache: { '': newest }, events: picked,
    expect: { text: 'lesson-96141.html', selected: 'l1', query: '', options: ['notes.html', 'deck.zip', 'lesson-96141.html'] } },
  { rule: 'M-A: typing the chosen file\'s exact name searches for it', from: hit('i0', 'index.html'), cache: { '': newest },
    events: [{ type: 'open' }, { type: 'type', text: '' }, { type: 'type', text: 'index.html' }],
    expect: { text: 'index.html', selected: null, query: 'index.html', options: [], status: 'searching…' } },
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
    expect: { query: 'lesson-9', options: ['lesson-9.html', 'lesson-96141.html'], status: '2 files match.' } },
  { rule: 'blur after an edit names the chosen file again', cache: { '': newest },
    events: [...picked, { type: 'open' }, { type: 'type', text: 'zz' }, { type: 'blur' }],
    expect: { text: 'lesson-96141.html', selected: 'l1', query: '', status: 'newest 2 of 443. type a name to narrow.' } },
  { rule: 'blur without a choice empties the field', cache: { '': newest }, events: [{ type: 'type', text: 'zz' }, { type: 'blur' }],
    expect: { text: '', selected: null, query: '' } },
  { rule: 'M-B: Escape with the list open closes it and names the chosen file again', cache: { '': newest },
    events: [...picked, { type: 'open' }, { type: 'type', text: 'x' }, { type: 'escape' }],
    expect: { text: 'lesson-96141.html', selected: 'l1', query: '', escape: 'pass' } },
  { rule: 'M-B: Escape with the list closed leaves the field as it is and goes to the dialog', cache: { '': newest },
    events: [...picked, { type: 'escape' }, { type: 'escape' }],
    expect: { text: 'lesson-96141.html', selected: 'l1', escape: 'pass' } },
  { rule: 'Escape with the list open and no choice keeps the typed text to edit', cache: { '': newest },
    events: [{ type: 'open' }, { type: 'type', text: 'zz' }, { type: 'escape' }],
    expect: { text: 'zz', selected: null, query: 'zz', escape: 'pass' } },
  { rule: 'an open list keeps Escape for itself', cache: { '': newest }, events: [{ type: 'open' }], expect: { escape: 'list' } },
  { rule: 'the × clears the choice and the text', cache: { '': newest }, events: [...picked, { type: 'clear' }],
    expect: { text: '', selected: null, query: '', options: ['notes.html', 'deck.zip'] } },
  { rule: 'a failed query shows its failure, not searching', cache: { '': newest },
    events: [{ type: 'type', text: 'slice-' }, { type: 'fail', query: 'slice-', error: 'request failed (500)' }],
    expect: { text: 'slice-', options: [], status: 'request failed (500)' } },
  { rule: 'retry keeps the query and searches again; its results then show', cache: { '': newest },
    events: [{ type: 'type', text: 'slice-' }, { type: 'fail', query: 'slice-', error: 'request failed (500)' }, { type: 'retry' }],
    expect: { text: 'slice-', query: 'slice-', status: 'searching…' } },
  { rule: 'a late failure of an earlier query does not fail the current one', cache: { '': newest, 'lesson-9': lessons },
    events: [{ type: 'type', text: 'slice-' }, { type: 'type', text: 'lesson-9' }, { type: 'fail', query: 'slice-', error: 'request failed (500)' }],
    expect: { status: '2 files match.' } },
  { rule: 'M-C: same-name files beyond the first page offer show more, without a narrowing hint that cannot help', cache: { '': newest },
    events: [{ type: 'type', text: 'index.html' }, { type: 'results', query: 'index.html', results: page(index, 120) }],
    expect: { more: true, status: 'first 50 of 120.' } },
  // N-2 (ux a2299b4): the field never holds a choice its text does not name, and Enter never continues with a hidden one.
  { rule: 'N-2a: select all + delete after a pick drops the choice; the emptied field closes its list; Enter does nothing', cache: { '': newest },
    events: [...picked, { type: 'type', text: '' }, { type: 'close', emptied: true }],
    expect: { text: '', selected: null, query: '', enter: 'none', escape: 'field' } },
  { rule: 'N-2b: typing after the chosen name drops the choice; a no-match list leaves Enter nothing to do', cache: { '': newest },
    events: [...picked, { type: 'open' }, { type: 'type', text: 'lesson-96141.htmlxyz' }, { type: 'results', query: 'lesson-96141.htmlxyz', results: page([]) }],
    expect: { text: 'lesson-96141.htmlxyz', selected: null, options: [], status: 'no HTML or ZIP files match “lesson-96141.htmlxyz”.', enter: 'none' } },
  { rule: 'N-2c: closing the list with its caret ends the edit like blur: the chosen file is named again', cache: { '': newest },
    events: [...picked, { type: 'open' }, { type: 'type', text: 'report' }, { type: 'results', query: 'report', results: report }, { type: 'close' }],
    expect: { text: 'lesson-96141.html', selected: 'l1', query: '', enter: 'pass', escape: 'pass' } },
  { rule: 'N-2d: IME text after a pick drops the choice as it is composed; Enter then does nothing', cache: { '': newest },
    events: [...picked, { type: 'open' }, { type: 'type', text: 'lesson-96141.htmlれぽ' }],
    expect: { text: 'lesson-96141.htmlれぽ', selected: null, status: 'searching…', enter: 'none' } },
  { rule: 'N-2: Escape after an edit with the list closed names the chosen file again and stays in the dialog', cache: { '': newest },
    events: [...picked, { type: 'type', text: '' }, { type: 'close', emptied: true }, { type: 'escape' }],
    expect: { text: 'lesson-96141.html', selected: 'l1', escape: 'pass' } },
  { rule: 'N-2: a dismissed list without a choice empties the field, like blur', cache: { '': newest },
    events: [{ type: 'open' }, { type: 'type', text: 'zz' }, { type: 'close' }],
    expect: { text: '', selected: null, query: '' } },
  { rule: 'Enter is the list\'s while it shows rows of the current query', cache: { '': newest, 'lesson-9': lessons },
    events: [{ type: 'open' }, { type: 'type', text: 'lesson-9' }], expect: { enter: 'list' } },
  // R-1 (ux 0631375): Enter continues with a choice the closed field names, and only then.
  { rule: 'R-1: a pick, then Enter with the list closed continues', cache: { '': newest }, events: picked,
    expect: { text: 'lesson-96141.html', selected: 'l1', enter: 'pass', source: 'l1', ready: true } },
  { rule: 'R-1: a kept choice continues on Enter even while the newest files load', from: lesson,
    events: [], expect: { text: 'lesson-96141.html', selected: 'l1', enter: 'pass' } },
  { rule: 'R-1: an edit after a pick, then Enter does nothing; the draft keeps the pick but cannot continue', cache: { '': newest },
    events: [...picked, { type: 'type', text: 'lesson-96141.htmlx' }],
    expect: { selected: null, enter: 'none', escape: 'field', source: 'l1', ready: false } },
  { rule: 'R-1: an emptied field, then Enter does nothing; Escape is the field\'s (it names the pick again)', cache: { '': newest },
    events: [...picked, { type: 'type', text: '' }, { type: 'close', emptied: true }],
    expect: { text: '', selected: null, enter: 'none', escape: 'field', source: 'l1', ready: false } },
  { rule: 'with nothing chosen, Enter with the list closed does nothing', cache: { '': newest },
    events: [{ type: 'type', text: 'zz' }], expect: { enter: 'none', source: null, ready: false } },
  { rule: 'review m2: a query that failed before reads searching while it is fetched again', cache: { '': newest },
    events: [{ type: 'type', text: 'slice-' }, { type: 'fail', query: 'slice-', error: 'request failed (500)' }, { type: 'type', text: 'slice-x' }, { type: 'type', text: 'slice-' }],
    expect: { status: 'searching…' } },
  { rule: 'review m3: a failed show more keeps the loaded rows and shows its failure on show more', cache: { '': newest },
    events: [{ type: 'open' }, { type: 'type', text: 'index.html' }, { type: 'results', query: 'index.html', results: page(index, 120) },
      { type: 'fail', query: 'index.html', error: 'request failed (500)' }],
    expect: { options: index.map(({ name }) => name), more: true, moreError: 'request failed (500)', status: 'first 50 of 120.', enter: 'list' } },
  { rule: 'a failed search offers retry as the list\'s Enter', cache: { '': newest },
    events: [{ type: 'open' }, { type: 'type', text: 'slice-' }, { type: 'fail', query: 'slice-', error: 'request failed (500)' }], expect: { enter: 'list' } },
  { rule: 'invariant: a mixed run of edits, picks, dismissals and failures never leaves a choice the text does not name', cache: { '': newest },
    events: [...picked, { type: 'open' }, { type: 'type', text: 'lesson' }, { type: 'results', query: 'lesson', results: lessons }, { type: 'escape' },
      { type: 'type', text: 'lesson-96141.html' }, { type: 'fail', query: 'lesson-96141.html', error: 'request failed (500)' }, { type: 'retry' },
      { type: 'results', query: 'lesson-96141.html', results: page([lesson]) }, { type: 'pick', id: 'l1' }, { type: 'type', text: 'x' }, { type: 'blur' },
      { type: 'open' }, { type: 'type', text: 'n' }, { type: 'clear' }, { type: 'type', text: 'notes' }, { type: 'close' }],
    expect: { text: '', selected: null, query: '' } },
  { rule: 'the newest list always says typing narrows, even when its shown page shares one name', cache: { '': page(index, 443) },
    events: [], expect: { status: 'newest 50 of 443. type a name to narrow.' } },
]

// The invariant, after every event of every row: a chosen file is the file the text names.
const holds = (field: Field) => !field.selected || field.text === field.selected.name

function run({ from, cache = {}, events }: Row): Seen & { broken: number[] } {
  const cached: Cached = query => cache[query]
  const broken: number[] = []
  const field = events.reduce((field: Field, event, at) => {
    const next = step(field, event, cached)
    if (!holds(next)) broken.push(at)
    return next
  }, start(from, cached))
  const view = shown(field)
  const draft = kept(field)
  return { text: field.text, selected: field.selected?.id ?? null, query: field.query, options: view.hits.map(({ name }) => name),
    status: view.status, more: view.more, moreError: view.moreError, enter: key(field, 'Enter', true), escape: key(field, 'Escape'), source: draft.source?.id ?? null, ready: draft.ready, broken }
}

test('artifactSearch: the publish file field keeps text, choice, query and results in agreement', () => {
  const failed = rows.flatMap(row => {
    const seen = run(row)
    const wrong = Object.entries(row.expect).filter(([key, value]) => !Bun.deepEquals(seen[key as keyof Seen], value))
      .map(([key, value]) => `${key} ${JSON.stringify(seen[key as keyof Seen])} != ${JSON.stringify(value)}`)
    if (seen.broken.length) wrong.push(`the choice is not the text's file after events ${seen.broken.join(', ')}`)
    return wrong.length ? [`${row.rule}: ${wrong.join('; ')}`] : []
  })
  expect(failed).toEqual([])
})
