export async function waitForArtifactFolder(page, name, href) {
  const breadcrumb = page.getByRole('link', { name, exact: true })
    .and(page.locator(`h1 .crumbs [aria-current="page"][href=${JSON.stringify(href)}]:visible`))
  const header = page.locator('main.artifacts-browser .page-header').filter({ has: breadcrumb })
  await header.getByRole('button', { name: 'upload', exact: true })
    .and(header.locator('button:enabled')).waitFor()
}
