// node web/check/artifact-navigation.proof.mjs (requires Playwright Chromium)
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { chromium, errors } from 'playwright'
import { waitForArtifactFolder } from './artifact-navigation.mjs'

const childPath = '/artifacts?folder=child'

test('folder navigation rejects the previous context and requires its own enabled Upload', async () => {
  const browser = await chromium.launch()
  try {
    const page = await browser.newPage()
    page.setDefaultTimeout(200)
    const render = (name, href, upload) => page.setContent(`
      <main class="artifacts-browser"><header>
        <h1>Artifacts</h1>
        <button ${upload ? '' : 'disabled'}>upload</button>
      </header><nav class="artifact-toolbar"><span class="crumbs"><a href="${href}" aria-current="page">${name}</a></span><button>upload</button></nav></main>
      <header class="content-header"><button>upload</button></header>`)
    const destination = () => waitForArtifactFolder(page, 'test folder', childPath)
    await render('artifacts', '/artifacts', true)
    await assert.rejects(destination, errors.TimeoutError, 'root Upload must not satisfy child navigation')
    await render('test folder', '/artifacts?folder=other', true)
    await assert.rejects(destination, errors.TimeoutError, 'same label in a different folder is not the destination')
    await render('test folder', childPath, false)
    await assert.rejects(destination, errors.TimeoutError, 'enabled Upload outside the destination header must not count')
    await render('test folder', childPath, true)
    await destination()
  } finally { await browser.close() }
})
