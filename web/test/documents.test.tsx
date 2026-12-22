import { expect, test } from 'bun:test'
import { readdir, readFile } from 'node:fs/promises'
import { renderToStaticMarkup } from 'react-dom/server'
import { UploadPanel } from '../src/pages/documents/UploadPanel'
import { VaultStatusState } from '../src/pages/documents/VaultStatusState'
import type { UploadBatchItem } from '../src/pages/documentsTypes'

test('setup_required state disables intake, shows local CLI commands, and has no inputs or key entry', () => {
  const html = renderToStaticMarkup(<VaultStatusState reason="setup_required" />)
  expect(html).toContain('Documents')
  expect(html).toContain('setup required')
  expect(html).toContain('Document intake is disabled')
  expect(html).toContain('bin/nm documents-key init')
  expect(html).toContain('bin/nm documents-key acknowledge-recovery')
  expect(html).toContain('never entered in the browser')
  expect(html).not.toContain('<input')
  expect(html).not.toContain('type="file"')
  expect(html).not.toContain('Upload')
})

test('key_unavailable state blocks intake, names host restore command, and has no inputs or key entry', () => {
  const html = renderToStaticMarkup(<VaultStatusState reason="key_unavailable" />)
  expect(html).toContain('Documents')
  expect(html).toContain('key unavailable')
  expect(html).toContain('bin/nm documents-key restore')
  expect(html).toContain('Never paste a recovery key into the browser')
  expect(html).not.toContain('<input')
  expect(html).not.toContain('Upload')
})

test('vault_corrupted and service_unavailable states keep Documents heading and alert copy', () => {
  const corrupted = renderToStaticMarkup(<VaultStatusState reason="vault_corrupted" />)
  expect(corrupted).toContain('<h1')
  expect(corrupted).toContain('Documents')
  expect(corrupted).toContain('integrity check failed')
  expect(corrupted).toContain('role="alert"')

  const unavailable = renderToStaticMarkup(<VaultStatusState reason="service_unavailable" />)
  expect(unavailable).toContain('<h1')
  expect(unavailable).toContain('Documents')
  expect(unavailable).toContain('service unavailable')
  expect(unavailable).toContain('role="alert"')
})

test('UploadPanel renders durable per-file states, 10-file overflow warning, and no fake percentage', () => {
  const fakeFile = new File(['abc'], 'scan.pdf', { type: 'application/pdf' })
  const items: UploadBatchItem[] = [
    {
      clientId: 'u1',
      label: 'passport-scan.pdf',
      sizeBytes: 24500,
      mime: 'application/pdf',
      externalId: 'web-1',
      file: fakeFile,
      status: 'processing',
      documentId: 'doc_11111111111111111111111111111111',
      errorCode: null,
      message: 'Encrypted and queued for local OCR.',
    },
    {
      clientId: 'u2',
      label: 'bad-magic.png',
      sizeBytes: 1200,
      mime: 'image/png',
      externalId: 'web-2',
      file: fakeFile,
      status: 'failed',
      documentId: null,
      errorCode: 'mime_mismatch',
      message: 'File contents do not match the declared file type.',
    },
    {
      clientId: 'u3',
      label: 'empty.pdf',
      sizeBytes: 0,
      mime: 'application/pdf',
      externalId: 'web-3',
      file: fakeFile,
      status: 'rejected',
      documentId: null,
      errorCode: 'empty_document',
      message: 'Empty file (0 B). Select a non-empty PDF or image.',
    },
  ]
  const html = renderToStaticMarkup(
    <UploadPanel
      items={items}
      droppedCount={2}
      onRetry={() => {}}
      onOpenDocument={() => {}}
      onDismiss={() => {}}
    />,
  )
  expect(html).toContain('passport-scan.pdf')
  expect(html).toContain('processing locally')
  expect(html).toContain('Open')
  expect(html).toContain('bad-magic.png')
  expect(html).toContain('File contents do not match the declared file type.')
  expect(html).toContain('Retry')
  expect(html).toContain('empty.pdf')
  expect(html).toContain('not accepted')
  expect(html).toContain('At most 10 files can be uploaded per selection')
  expect(html).toContain('2 extra files were not queued')
  expect(html).not.toMatch(/\b\d{1,3}%/)
})

test('documents web sources use no persistent browser storage, no tax packet UI, and no original_filename display', async () => {
  const files = [
    new URL('../src/pages/documents.tsx', import.meta.url),
    new URL('../src/pages/documentsApi.ts', import.meta.url),
    new URL('../src/pages/documentsTypes.ts', import.meta.url),
  ]
  const subDir = new URL('../src/pages/documents/', import.meta.url)
  for (const name of await readdir(subDir)) {
    if (/\.tsx?$/.test(name)) files.push(new URL(name, subDir))
  }
  for (const file of files) {
    const source = await readFile(file, 'utf8')
    expect(source).not.toMatch(/\blocalStorage\b|\bsessionStorage\b|\bindexedDB\b|document\.cookie/)
    expect(source).not.toMatch(/\/documents\/api\/tax\b|tax\s*packet/i)
    expect(source).not.toMatch(/\boriginal_filename\b/)
    expect(source).not.toMatch(/\bdangerouslySetInnerHTML\b/)
  }
})
