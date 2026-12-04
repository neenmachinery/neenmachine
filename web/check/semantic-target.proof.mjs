// node web/check/semantic-target.proof.mjs (requires Playwright Chromium)
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { chromium, errors } from 'playwright'
import { target } from './semantic-target.mjs'

test('the named option is clickable through presentational markup in the chosen column', async () => {
  const browser = await chromium.launch()
  try {
    const page = await browser.newPage()
    const column = (name) => `<div role="listbox" aria-label="${name}">
      <div role="option" onclick="this.setAttribute('aria-selected', 'true')" aria-selected="false">
        <span><span class="label">test folder</span></span><span class="overlay" aria-hidden="true"></span>
      </div></div>`
    await page.setContent(`<style>
      [role=option] { position: relative; padding: 12px; }
      .label { pointer-events: none; }
      .overlay { position: absolute; inset: 0; }
    </style>${column('artifacts')}${column('current folder')}`)
    assert.equal(await target(page, 'option', 'test folder').count(), 2)
    const current = target(page, 'listbox', 'current folder')
    await assert.rejects(current.getByText('test folder', { exact: true }).click({ trial: true, timeout: 200 }),
      (error) => error instanceof errors.TimeoutError && error.message.includes('intercepts pointer events'))
    await target(current, 'option', 'test folder').click()
    assert.equal(await target(current, 'option', 'test folder').getAttribute('aria-selected'), 'true')
    assert.equal(await target(target(page, 'listbox', 'artifacts'), 'option', 'test folder').getAttribute('aria-selected'), 'false')
  } finally { await browser.close() }
})
