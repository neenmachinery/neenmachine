// The publish dialog's artifact file field: one owner for its typed text, the chosen file, and the results it shows.
// The field is select-like: out of editing it names the chosen file and lists the newest files; any typed text is a
// search on the server, and a list only ever shows the results of the field's own query.

export type Hit = { id: string; name: string; path?: string }
export type Results = { hits: Hit[]; total: number }

export type Field = {
  text: string // what the input shows
  selected?: Hit // the publish source
  query: string // the query whose results the list is for: the typed text, or '' (newest files) out of editing
  results?: Results // results of `query`, never of another query
  status: 'pending' | 'ready' | 'failed'
  error?: string
  open: boolean // the list is open
}

export type FieldEvent =
  | { type: 'open' } | { type: 'close' } | { type: 'blur' } | { type: 'escape' } | { type: 'clear' } | { type: 'retry' }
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
const settle = (field: Field, cached: Cached): Field => show({ ...field, text: field.selected?.name ?? '', open: false }, '', cached)

export function step(field: Field, event: FieldEvent, cached = none): Field {
  switch (event.type) {
    case 'open': return { ...field, open: true }
    case 'close': return { ...field, open: false }
    // Any typed text searches, even the chosen file's exact name.
    case 'type': return show({ ...field, text: event.text }, event.text.trim(), cached)
    case 'results': return event.query === field.query ? { ...field, results: event.results, status: 'ready', error: undefined } : field
    case 'fail': return event.query === field.query ? { ...field, status: 'failed', error: event.error } : field
    case 'pick': {
      const hit = shown(field).hits.find(hit => hit.id === event.id)
      return hit ? settle({ ...field, selected: hit }, cached) : field
    }
    case 'blur': return settle(field, cached)
    // An open list closes and the chosen file is named again; typed text without a choice stays to edit.
    case 'escape': return !field.open ? field : field.selected ? settle(field, cached) : { ...field, open: false }
    case 'clear': return show({ ...field, selected: undefined, text: '' }, '', cached)
    case 'retry': return field.status === 'failed' ? { ...field, status: 'pending', error: undefined } : field
  }
}

// Escape with the list closed belongs to the dialog (it closes), not to the field.
export const passesEscape = (field: Field) => !field.open

// What the field shows: the options (the current query's results only; the newest list keeps the chosen file),
// whether more results can load, the status line, and the label of an empty list.
export function shown({ query, results, status, selected, error }: Field) {
  const ready = status === 'ready' && !!results
  let hits = ready ? results.hits : []
  if (ready && !query && selected && !hits.some(hit => hit.id === selected.id)) hits = [...hits, selected]
  const line = ready ? describe(query, results) : status === 'failed' ? error ?? 'could not load files.' : query ? 'searching…' : 'loading files…'
  return { hits, ready, more: ready && results.hits.length < results.total, status: line, empty: status === 'failed' ? 'could not load files.' : line }
}

function describe(query: string, { hits, total }: Results) {
  if (!total) return query ? `no HTML or ZIP files match “${query}”.` : 'no HTML or ZIP files in artifacts yet.'
  if (total > hits.length) {
    // Typing more narrows only when the shown names differ; identical names (many index.html) page with show more.
    const narrows = new Set(hits.map(hit => hit.name.toLowerCase())).size > 1
    return `${query ? 'first' : 'newest'} ${hits.length} of ${total}.${narrows ? ' type a name to narrow.' : ''}`
  }
  return `${total} ${total === 1 ? 'file' : 'files'}${query ? ' match' : ''}.`
}
