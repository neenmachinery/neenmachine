// Run against a local Vite server: node check/tasks-label-validation.mjs http://127.0.0.1:<port>
import assert from 'node:assert/strict'
import { chromium } from 'playwright'

const base = process.argv[2]
const emptyPage = { items: [], total: 0, limit: 50, offset: 0 }
const refusal = { status: 422, json: { detail: 'request failed (422)' } }
const browser = await chromium.launch()
try {
  const page = await browser.newPage({ serviceWorkers: 'block' })
  await page.route('**/tasks/api/projects?*', route => route.fulfill({ json: emptyPage }))
  const labels = []
  await page.route('**/tasks/api/tickets?*', route => {
    const label = new URL(route.request().url()).searchParams.get('label')
    labels.push(label)
    return route.fulfill(label === 'not a label' ? refusal : { json: { items: [], next_cursor: null, has_more: false } })
  })
  await page.goto(`${base}/tasks`)
  await page.getByRole('button', { name: /^filters/ }).click()
  const filters = page.getByRole('dialog', { name: 'filter tickets' })
  const label = filters.getByRole('searchbox', { name: 'label' })
  await label.fill('not a label')
  await label.press('Enter')
  const alert = page.getByRole('alert')
  await alert.waitFor({ timeout: 5000 })
  const invalidLabel = {
    error: await alert.innerText(), filtersVisible: await filters.isVisible(), url: page.url(), labels: [...labels],
  }

  await page.route('**/tasks/api/tickets?*', route => route.fulfill(refusal))
  await page.goto(`${base}/tasks?label=web`)
  await alert.waitFor({ timeout: 5000 })
  const requestError = await alert.innerText()

  assert.deepEqual({ invalidLabel, requestError }, {
    invalidLabel: {
      error: 'labels must start with a letter or number and use only lowercase letters, numbers, _ or - (32 max each). separate up to 20 labels with commas.',
      filtersVisible: true, url: `${base}/tasks`, labels: [null],
    },
    requestError: 'request failed (422)',
  }, 'invalid labels stay inline without a request; tickets-loader 422s show a request error')
} finally {
  await browser.close()
}
