// Focused browser check for NM-224:
// 1. Shared Button busy sets aria-busy="true" and aria-disabled="true" while staying focusable and blocking duplicate presses,
//    and removes aria-busy when idle.
// 2. Revoking a relay enrollment token clears stale ?id= selection, never focuses "access record unavailable", and lands focus
//    on the next token/machine row in list order, the previous row if it was last, or the list group heading when no row remains,
//    on desktop and phone, while preserving existing machine revoke behavior.
//
// Usage: after `cd web && bun run build`, run `cd web && node check/relay-revoke-focus.mjs`
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { chromium } from 'playwright'
import { preview } from 'vite'

const hex = (n) => n.toString(16).padStart(32, '0')
const now = '2026-12-22T12:00:00Z'
const future = '2099-01-01T00:00:00Z'

const activeMachine = { id: hex(1), slug: 'desk-active', created_at: now, revoked_at: null }
const revokedMachine = { id: hex(2), slug: 'desk-revoked', created_at: now, revoked_at: now }
const token1 = { id: hex(10), created_at: now, expires_at: future }
const token2 = { id: hex(11), created_at: now, expires_at: future }

const DELETE_WAIT_MS = 10_000

function hold() {
  let resolve
  const promise = new Promise((ok) => { resolve = ok })
  return { promise, resolve }
}

async function waitWithDeadline(promise, ms, message) {
  let timer
  try {
    return await Promise.race([
      promise,
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error(message)), ms)
      }),
    ])
  } finally {
    clearTimeout(timer)
  }
}

async function readFocus(page) {
  return page.evaluate(async () => {
    await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))
    const el = document.activeElement
    if (!el || el === document.body) return { tag: 'BODY', text: '', dataId: null, isGroupHeading: false, visibleRing: false }
    const ring = getComputedStyle(el, el.matches('.row > a, .list-select-row') ? '::after' : null)
    const visibleRing = el.matches(':focus-visible') && ring.outlineStyle === 'solid' && parseFloat(ring.outlineWidth) >= 2
    return {
      tag: el.tagName,
      text: (el.textContent ?? '').replace(/\s+/g, ' ').trim(),
      dataId: el.dataset.id ?? null,
      isGroupHeading: el.matches('h2.group-label'),
      ariaBusy: el.getAttribute('aria-busy'),
      ariaDisabled: el.getAttribute('aria-disabled'),
      disabled: 'disabled' in el ? Boolean(el.disabled) : false,
      visibleRing,
    }
  })
}

async function runScenario(browser, base, spec) {
  const { name, viewport, initialMachines, initialTokens, selectId, kind, credentialId, verifyBusy, pointer, expectUrl, expectFocus } = spec
  const touch = viewport.width <= 700
  const context = await browser.newContext({ viewport, hasTouch: touch, isMobile: touch, serviceWorkers: 'block' })
  let page
  let closed = false

  let machines = initialMachines.map((m) => ({ ...m }))
  let tokens = initialTokens.map((t) => ({ ...t }))
  let deleteCalls = 0
  const gate = verifyBusy ? hold() : null
  const deleteStarted = verifyBusy ? hold() : null

  try {
    page = await context.newPage()
    page.setDefaultTimeout(5000)

    await page.route('**/api/**', async (route) => {
      const request = route.request()
      const url = new URL(request.url())
      const path = url.pathname
      if (path === '/api/services') return route.fulfill({ json: { services: [] } })
      if (path === '/relay/api/admin/messages' || path === '/relay/api/admin/joins') {
        return route.fulfill({ json: { items: [], next_cursor: null } })
      }
      if (path === '/relay/api/admin/machines' && request.method() === 'GET') {
        return route.fulfill({ json: { items: machines, next_cursor: null } })
      }
      if (path === '/relay/api/admin/enrollment-tokens' && request.method() === 'GET') {
        return route.fulfill({ json: { items: tokens, next_cursor: null } })
      }
      if (request.method() === 'DELETE' && path === `/relay/api/admin/${kind}/${credentialId}`) {
        deleteCalls++
        deleteStarted?.resolve()
        if (gate) await gate.promise
        if (closed) return route.abort().catch(() => {})
        if (kind === 'enrollment-tokens') tokens = tokens.filter((t) => t.id !== credentialId)
        else machines = machines.map((m) => m.id === credentialId ? { ...m, revoked_at: now } : m)
        return route.fulfill({ json: { ok: true } })
      }
      return route.abort()
    })

    await page.goto(`${base}/relay?view=machines&id=${selectId}`)
    const openerName = kind === 'machines' ? 'revoke machine…' : 'revoke token…'
    const opener = page.getByRole('button', { name: openerName, exact: true })
    await opener.waitFor({ state: 'visible' })
    if (pointer) {
      await opener.click()
    } else {
      await opener.focus()
      await page.keyboard.press('Enter')
    }

    const confirm = page.getByRole('button', { name: 'confirm revoke', exact: true })
    await confirm.waitFor({ state: 'visible' })

    if (verifyBusy) {
      assert.equal(await confirm.getAttribute('aria-busy'), null, `${name}: idle button must not have aria-busy`)
    }

    if (pointer) {
      await confirm.click()
    } else {
      await confirm.focus()
      await page.keyboard.press('Enter')
    }

    if (verifyBusy) {
      await waitWithDeadline(
        deleteStarted.promise,
        DELETE_WAIT_MS,
        `${name}: timed out waiting ${DELETE_WAIT_MS}ms for DELETE /relay/api/admin/${kind}/${credentialId}`,
      )
      const busyBtn = page.getByRole('button', { name: 'revoking…', exact: true })
      await busyBtn.waitFor({ state: 'visible' })
      const busyFocus = await readFocus(page)
      assert.equal(busyFocus.tag, 'BUTTON', `${name}: busy button must stay focused`)
      assert.equal(busyFocus.disabled, false, `${name}: busy button must remain focusable (not natively disabled)`)
      assert.equal(busyFocus.ariaDisabled, 'true', `${name}: busy button must have aria-disabled="true"`)
      assert.equal(busyFocus.ariaBusy, 'true', `${name}: busy button must have aria-busy="true"`)
      // Duplicate press while busy must not trigger a second DELETE.
      await page.keyboard.press('Enter')
      await page.waitForTimeout(80)
      assert.equal(deleteCalls, 1, `${name}: duplicate Enter while busy must not send a second request`)
      gate.resolve()
    }

    await page.getByRole('dialog').waitFor({ state: 'detached' })
    await page.waitForTimeout(200)

    const after = await readFocus(page)
    assert.notEqual(after.text.toLowerCase(), 'access record unavailable', `${name}: focus must not land on "access record unavailable" (got ${after.tag} "${after.text}")`)
    const currentUrl = new URL(page.url())
    assert.equal(`${currentUrl.pathname}${currentUrl.search}`, expectUrl, `${name}: coherent URL state`)
    assert.equal(await page.getByRole('heading', { name: 'access record unavailable' }).count(), 0,
      `${name}: must not render "access record unavailable"`)
    assert.equal(after.visibleRing, !pointer, `${name}: ${pointer ? 'pointer' : 'keyboard'} revoke ring mismatch (got ${JSON.stringify(after)})`)

    if (expectFocus.dataId) {
      assert.equal(after.tag, 'A', `${name}: expected row link focus, got ${JSON.stringify(after)}`)
      assert.equal(after.dataId, expectFocus.dataId, `${name}: expected row ${expectFocus.dataId}, got ${JSON.stringify(after)}`)
    } else if (expectFocus.groupHeading) {
      assert.equal(after.tag, 'H2', `${name}: expected group heading focus, got ${JSON.stringify(after)}`)
      assert.equal(after.isGroupHeading, true, `${name}: expected .group-label heading, got ${JSON.stringify(after)}`)
    } else if (expectFocus.detailHeading) {
      assert.equal(after.tag, 'H2', `${name}: expected detail heading focus, got ${JSON.stringify(after)}`)
      assert.equal(after.text, expectFocus.detailHeading, `${name}: expected detail heading "${expectFocus.detailHeading}", got ${JSON.stringify(after)}`)
      assert.equal(await page.getByText(/^this machine is revoked/).count(), 1, `${name}: revoked machine notice must remain visible`)
    }

    console.log(`PASS ${name} -> ${after.tag} ${after.dataId ?? after.text}`)
  } finally {
    closed = true
    gate?.resolve()
    deleteStarted?.resolve()
    await page?.unrouteAll({ behavior: 'ignoreErrors' }).catch(() => {})
    await context.close()
  }
}

const server = await preview({ root: fileURLToPath(new URL('..', import.meta.url)), preview: { host: '127.0.0.1', port: 0 } })
const base = `http://127.0.0.1:${server.httpServer.address().port}`
let browser
const failures = []
const desktop = { width: 1440, height: 900 }
const phone = { width: 390, height: 844 }

const scenarios = [
  {
    name: 'desktop: busy button + revoke token lands on next token row',
    viewport: desktop,
    initialMachines: [activeMachine, revokedMachine],
    initialTokens: [token1, token2],
    selectId: `t-${token1.id}`,
    kind: 'enrollment-tokens',
    credentialId: token1.id,
    verifyBusy: true,
    expectUrl: '/relay?view=machines',
    expectFocus: { dataId: `t-${token2.id}` },
  },
  {
    name: 'desktop: revoke last token lands on next machine row in list order',
    viewport: desktop,
    initialMachines: [activeMachine, revokedMachine],
    initialTokens: [token1],
    selectId: `t-${token1.id}`,
    kind: 'enrollment-tokens',
    credentialId: token1.id,
    expectUrl: '/relay?view=machines',
    expectFocus: { dataId: `m-${revokedMachine.id}` },
  },
  {
    name: 'desktop: revoke final row token lands on previous row',
    viewport: desktop,
    initialMachines: [activeMachine],
    initialTokens: [token1],
    selectId: `t-${token1.id}`,
    kind: 'enrollment-tokens',
    credentialId: token1.id,
    expectUrl: '/relay?view=machines',
    expectFocus: { dataId: `m-${activeMachine.id}` },
  },
  {
    name: 'phone: revoke final row token closes sheet and lands on previous row',
    viewport: phone,
    initialMachines: [activeMachine],
    initialTokens: [token1],
    selectId: `t-${token1.id}`,
    kind: 'enrollment-tokens',
    credentialId: token1.id,
    expectUrl: '/relay?view=machines',
    expectFocus: { dataId: `m-${activeMachine.id}` },
  },
  {
    name: 'desktop: revoke sole token lands on list group heading',
    viewport: desktop,
    initialMachines: [],
    initialTokens: [token1],
    selectId: `t-${token1.id}`,
    kind: 'enrollment-tokens',
    credentialId: token1.id,
    expectUrl: '/relay?view=machines',
    expectFocus: { groupHeading: true },
  },
  {
    name: 'phone: revoke sole token closes sheet and lands on list group heading',
    viewport: phone,
    initialMachines: [],
    initialTokens: [token1],
    selectId: `t-${token1.id}`,
    kind: 'enrollment-tokens',
    credentialId: token1.id,
    expectUrl: '/relay?view=machines',
    expectFocus: { groupHeading: true },
  },
  {
    name: 'desktop: pointer revoke token lands on next token row without spurious ring',
    viewport: desktop,
    initialMachines: [activeMachine],
    initialTokens: [token1, token2],
    selectId: `t-${token1.id}`,
    kind: 'enrollment-tokens',
    credentialId: token1.id,
    pointer: true,
    expectUrl: '/relay?view=machines',
    expectFocus: { dataId: `t-${token2.id}` },
  },
  {
    name: 'desktop: machine revoke behavior preserved (stays selected, focuses machine heading)',
    viewport: desktop,
    initialMachines: [activeMachine],
    initialTokens: [token1],
    selectId: `m-${activeMachine.id}`,
    kind: 'machines',
    credentialId: activeMachine.id,
    verifyBusy: true,
    expectUrl: `/relay?view=machines&id=m-${activeMachine.id}`,
    expectFocus: { detailHeading: activeMachine.slug },
  },
]

try {
  browser = await chromium.launch()
  for (const scenario of scenarios) {
    try {
      await runScenario(browser, base, scenario)
    } catch (error) {
      failures.push(`${scenario.name}: ${error.message}`)
    }
  }
} finally {
  await browser?.close()
  await server.close()
}

assert.equal(failures.join('\n'), '', 'NM-224 focused relay revoke and busy button checks failed')
console.log(`relay-revoke-focus: ${scenarios.length} scenarios passed`)
