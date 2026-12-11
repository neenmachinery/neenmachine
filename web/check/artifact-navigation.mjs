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
    .and(page.locator(`h1 .crumbs [aria-current="page"][href=${JSON.stringify(href)}]:visible`))
  const header = page.locator('main.artifacts-browser .content-header').filter({ has: breadcrumb })
  await header.getByRole('button', { name: 'upload', exact: true })
    .and(header.locator('button:enabled')).waitFor()
}
