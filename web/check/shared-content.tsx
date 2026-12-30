import '../src/app.css'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router'
import { Preview } from '../src/ArtifactPreview'
import type { Artifact } from '../src/pages/artifactsApi'
import { CodeBlock, DiffBlock, Markdown, Terminal } from '../src/Markdown'
import { Facts, Meter, Note, PageHeader, ReadingHeading, StatGrid, StatusBadge } from '../src/ui'

const long = 'snapshot-0123456789abcdef'.repeat(8)
const command = `const snapshot = "${long}";`
const fence = '\n\n```ts\n' + command + '\n```'
const prose = `## Retained snapshots

A completed export can be verified locally. Use <kbd>Enter</kbd> to open the file, or see the [format reference](https://example.org/format) before checking the \`sha256\`.

> A digest identifies the contents, not the file name.

| Check | Details | State |
| :-- | :-- | :-- |
| Digest | ${long} | stable |
| Copy | verified | ready |

<details><summary>read the retention policy</summary>

The latest two snapshots are retained.

</details>` + fence

function file(name: string, kind: 'csv' | 'text' | 'markdown', size = 1024): Artifact {
  return { name, kind, size, id: name, mime: 'text/plain', sha256: '', folder_id: null, created_at: '', raw_url: `/fixture/${name}`, download_url: `/fixture/${name}` }
}

const fallback = '> '.repeat(65) + long
const tones = ['neutral', 'good', 'warn', 'bad'] as const
const noteTones = ['neutral', 'tip', 'warn', 'danger'] as const

createRoot(document.getElementById('root')!).render(<QueryClientProvider client={new QueryClient()}><MemoryRouter>
  <main className="mx-auto box-border w-full max-w-data px-gutter py-5">
    <PageHeader title="Snapshot review" description="Read-only export results." />
    <ReadingHeading>Export facts</ReadingHeading>
    <div id="badges" className="flex flex-wrap items-start gap-2">
      {tones.map((tone, i) => <StatusBadge key={tone} tone={tone}>{['queued', 'verified', 'retry due', 'failed'][i]}</StatusBadge>)}
      <StatusBadge tone="bad" subdued>historical</StatusBadge>
      <StatusBadge tone="good">{long}</StatusBadge>
    </div>
    <Facts rows={[[`digest-${long}`, long], ['encoded size', '8.2 MiB'], ['retained copies', 2]]} />
    <StatGrid rows={ [['files checked', '72'], ['retries', '0'], [`export-${long}`, long]] } />
    <div className="my-4 grid gap-2">
      {[50, 82, 96].map(value => <Meter key={value} value={value} label={`usage ${value}%`} />)}
    </div>
    <div id="notes">
      {noteTones.map((tone, i) => <Note key={tone} tone={tone} label={['notice', 'tip', 'retry', 'failed'][i]}>{i === 2 ? `Retry the export for ${long}.` : 'The copy on disk is unchanged.'}</Note>)}
    </div>
    <section id="reading"><h2>Markdown</h2><Markdown text={prose} /></section>
    <section id="agent"><h2>Agent response</h2><Markdown text={prose} agent /></section>
    <section className="preview" id="preview">
      <h2>Artifact previews</h2>
      <Preview artifact={file('export.csv', 'csv')} />
      <Preview artifact={file('wide.csv', 'csv')} />
      <Preview artifact={file('snapshot.ts', 'text')} />
      <Preview artifact={file('readme.md', 'markdown')} />
    </section>
    <section id="patch"><h2>Patch</h2><DiffBlock patch={`@@ -1 +1 @@\n-old\n+${long}\n context`} label="snapshot diff" /></section>
    <section id="terminal"><h2>Terminal</h2><Terminal lines={[
      { kind: 'prompt', text: '$ verify export.csv' }, { text: long }, { kind: 'good', text: 'digest matches' }, { kind: 'bad', text: 'remote copy unavailable' },
    ]} /></section>
    <section id="fallback"><h2>Plain text</h2><Markdown text={fallback} /><Markdown text={fallback} agent /></section>
    <section id="empty"><h2>Empty</h2><StatusBadge>{''}</StatusBadge><Facts rows={[]} /><Note>{null}</Note><StatGrid rows={[]} />
      <Meter label="no measurement" value={NaN} /><Markdown text="" /><Markdown text="" agent />
      <CodeBlock>{''}</CodeBlock><DiffBlock patch="" label="empty diff" /><Terminal lines={[]} />
      <Preview artifact={file('empty.csv', 'csv', 0)} />
    </section>
  </main>
</MemoryRouter></QueryClientProvider>)
