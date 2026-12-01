// A naive, quote-aware CSV reader for previews: commas (or `delimiter`, a tab for TSV) split fields,
// double quotes wrap fields that hold commas, quotes ("" inside) or line breaks. Stops after `limit` rows.
export function parseCsv(text: string, limit: number, delimiter = ','): string[][] {
  const rows: string[][] = []
  let row: string[] = []
  let field = ''
  let quoted = false
  for (let i = 0; i < text.length && rows.length < limit; i++) {
    const char = text[i]
    if (quoted) {
      if (char === '"' && text[i + 1] === '"') {
        field += '"'
        i++
      } else if (char === '"') quoted = false
      else field += char
    } else if (char === '"' && field === '') quoted = true
    else if (char === delimiter) {
      row.push(field)
      field = ''
    } else if (char === '\n' || char === '\r') {
      if (char === '\r' && text[i + 1] === '\n') i++
      row.push(field)
      rows.push(row)
      row = []
      field = ''
    } else field += char
  }
  if ((field || row.length) && rows.length < limit) rows.push([...row, field])
  return rows
}

// The preview of a csv or tsv file (it runs in text.worker.ts): at most `tableRows` rows below the header,
// `maxColumns` columns and `maxCells` cells, so a crafted file (one line of 500 000 fields) stays small.
export const maxCells = 10_000
export const maxColumns = 100
const tableRows = 200
// `cells`: how many cells `rows` holds; `cut`: the file has more.
export type Table = { rows: string[][]; cells: number; cut: boolean }

export function previewTable(text: string, delimiter: string): Table {
  const rows = parseCsv(text, tableRows + 2, delimiter)
  const columns = Math.min(maxColumns, rows.reduce((most, row) => Math.max(most, row.length), 1))
  const kept = rows.slice(0, Math.min(tableRows + 1, Math.floor(maxCells / columns))).map((row) => row.slice(0, columns))
  const cells = kept.reduce((sum, row) => sum + row.length, 0)
  return { rows: kept, cells, cut: kept.length < rows.length || rows.some((row) => row.length > columns) }
}
