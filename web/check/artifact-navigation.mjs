import assert from 'node:assert/strict'
import { safeURL } from './served-assets.mjs'

export function artifactNavigationURL(ref, origin) {
  const url = safeURL(ref, new URL(origin))
  assert.ok((url.protocol === 'https:' || url.protocol === 'http:') && !url.username && !url.password &&
    url.pathname === '/artifacts', 'expected an artifacts navigation URL')
  return url.href
}

export async function waitForArtifactFolder(page, name, href) {
  const breadcrumb = page.getByRole('link', { name, exact: true })
    .and(page.locator(`:scope > .artifact-toolbar .crumbs [aria-current="page"][href=${JSON.stringify(href)}]:visible`))
  const browser = page.locator('main.artifacts-browser').filter({ has: breadcrumb })
  const header = browser.locator(':scope > header')
  await header.getByRole('button', { name: 'upload', exact: true })
    .and(header.locator('button:enabled')).waitFor()
}
