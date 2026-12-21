import { expect, test } from 'bun:test'
import { renderToStaticMarkup } from 'react-dom/server'
import { Component as DocumentsPage } from '../src/pages/documents'

test('documents page renders setup-required placeholder without intake or browser key entry', () => {
  const html = renderToStaticMarkup(<DocumentsPage />)
  expect(html).toContain('Documents')
  expect(html).toContain('setup required')
  expect(html).toContain('Document intake is disabled')
  expect(html).toContain('never entered in the browser')
  expect(html).not.toContain('<input')
  expect(html).not.toContain('type="file"')
  expect(html).not.toContain('Upload')
})

test('documents route and nav icon are registered in the shell', async () => {
  const main = await Bun.file(new URL('../src/main.tsx', import.meta.url)).text()
  const shell = await Bun.file(new URL('../src/AppShell.tsx', import.meta.url)).text()
  expect(main).toContain("path: '/documents', name: 'documents'")
  expect(shell).toContain("'/documents':")
})
