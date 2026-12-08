// The publish dialog's artifact file field: one owner for its typed text, the chosen file, and the results it shows.
// The field is select-like: out of editing it names the chosen file and lists the newest files; any typed text is a
// search on the server, and a list only ever shows the results of the field's own query.
// Invariant: the field never holds a choice its text does not name. An edit drops the choice at once; it is kept only to
// restore, which blur, Escape and dismissing the list do.

export type Hit = { id: string; name: string; path?: string }
export type Results = { hits: Hit[]; total: number }

export type Field = {
  text: string // what the input shows
  selected?: Hit // the publish source; when set, `text` is its name
  restore?: Hit // the choice an edit dropped, named and chosen again when editing ends
  query: string // the query whose results the list is for: the typed text, or '' (newest files) out of editing
  results?: Results // results of `query`, never of another query
  status: 'pending' | 'ready' | 'failed'
  error?: string // the failure of `query`; with results loaded, of its next page
  open: boolean // the list is open
}

export type FieldEvent =
  // `close`: the list was dismissed (its caret, a press outside, a pick), which ends editing like `blur`; or, `emptied`,
  // Base UI closed it because the text was emptied, which is still editing.
  | { type: 'open' } | { type: 'close'; emptied?: boolean } | { type: 'blur' } | { type: 'escape' } | { type: 'clear' } | { type: 'retry' }
  | { type: 'type'; text: string }
  | { type: 'pick'; id: string }
  | { type: 'results'; query: string; results: Results }
  | { type: 'fail'; query: string; error: string }

// Results already loaded for a query (the query cache), so a known query shows them at once.
export type Cached = (query: string) => Results | undefined
const none: Cached = () => undefined

export function start(selected?: Hit, cached = none): Field {
  const results = cached('')
  return { text: selected?.name ?? '', selected, query: '', results, status: results ? 'ready' : 'pending', open: false }
}

function show(field: Field, query: string, cached: Cached): Field {
  if (query === field.query) return field
  const results = cached(query)
  return { ...field, query, results, status: results ? 'ready' : 'pending', error: undefined }
}

// Out of editing: the field names the chosen file (or nothing) and lists the newest files.
function settle(field: Field, cached: Cached): Field {
  const selected = field.selected ?? field.restore
  return show({ ...field, text: selected?.name ?? '', selected, restore: undefined, open: false }, '', cached)
}

export function step(field: Field, event: FieldEvent, cached = none): Field {
  switch (event.type) {
    case 'open': return { ...field, open: true }
    case 'close': return event.emptied ? { ...field, open: false } : settle(field, cached)
    case 'blur': return settle(field, cached)
    // Any typed text (typing, paste, IME) drops the choice and searches, even for the chosen file's exact name.
    case 'type': return show({ ...field, text: event.text, selected: undefined, restore: field.selected ?? field.restore }, event.text.trim(), cached)
    case 'results': return event.query === field.query ? { ...field, results: event.results, status: 'ready', error: undefined } : field
    // A failed next page keeps the loaded results; the failure shows on `show more`.
    case 'fail': return event.query !== field.query ? field : { ...field, status: field.results ? 'ready' : 'failed', error: event.error }
    case 'pick': {
      const hit = shown(field).hits.find(hit => hit.id === event.id)
      return hit ? settle({ ...field, selected: hit }, cached) : field
    }
    // Escape ends an edit (the chosen file is named again) or closes an open list; typed text without a choice stays.
    case 'escape': return passesEscape(field) ? field : field.restore ? settle(field, cached) : { ...field, open: false }
    case 'clear': return show({ ...field, selected: undefined, restore: undefined, text: '' }, '', cached)
    case 'retry': return field.status === 'failed' ? { ...field, status: 'pending', error: undefined } : field
  }
}

// Escape with the list closed and no edit to undo belongs to the dialog (it closes), not to the field.
export const passesEscape = (field: Field) => !field.open && !field.restore

// What the field shows: the options (the current query's results only; the newest list keeps the chosen file),
// whether more results can load (and why the last try failed), the status line (also the label of an empty list), and
// whether Enter is the list's (it acts on the highlighted row: a file, show more, or retry after a failure); otherwise
// Enter does nothing, so it never continues with a choice the field does not show.
export function shown({ query, results, status, selected, error, open }: Field) {
  const ready = status === 'ready' && !!results
  let hits = ready ? results.hits : []
  if (ready && !query && selected && !hits.some(hit => hit.id === selected.id)) hits = [...hits, selected]
  const line = ready ? describe(query, results) : status === 'failed' ? error ?? 'could not load files.' : query ? 'searching…' : 'loading files…'
  const more = ready && results.hits.length < results.total
  return { hits, ready, more, moreError: more ? error : undefined, status: line, enter: open && (hits.length > 0 || status === 'failed') }
}

function describe(query: string, { hits, total }: Results) {
  if (!total) return query ? `no HTML or ZIP files match “${query}”.` : 'no HTML or ZIP files in artifacts yet.'
  if (total > hits.length) {
    // Typing narrows the newest files, and a search whose shown names differ; identical names (many index.html) page
    // with show more.
    const narrows = !query || new Set(hits.map(hit => hit.name.toLowerCase())).size > 1
    return `${query ? 'first' : 'newest'} ${hits.length} of ${total}.${narrows ? ' type a name to narrow.' : ''}`
  }
  return `${total} ${total === 1 ? 'file' : 'files'}${query ? ' match' : ''}.`
}
