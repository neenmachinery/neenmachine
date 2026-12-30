import assert from 'node:assert/strict'
import { createServer } from 'node:http'
import { readFile, stat } from 'node:fs/promises'
import { extname, join, resolve } from 'node:path'
import { chromium, webkit } from 'playwright'

const NOW = '2026-12-21T12:00:00Z'
const PNG_1X1 = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=',
  'base64',
)
const PDF_BYTES = Buffer.from('%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n')

const MIME_BY_EXT = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.woff2': 'font/woff2',
  '.json': 'application/json; charset=utf-8',
  '.webmanifest': 'application/manifest+json; charset=utf-8',
}

async function startStaticDist(distDir) {
  const root = resolve(distDir)
  const server = createServer(async (req, res) => {
    const pathname = new URL(req.url || '/', 'http://127.0.0.1').pathname
    const safe = pathname.replace(/^\/+/, '')
    let filePath = join(root, safe || 'index.html')
    try {
      const info = await stat(filePath)
      if (info.isDirectory()) filePath = join(root, 'index.html')
    } catch {
      filePath = join(root, 'index.html')
    }
    const body = await readFile(filePath)
    res.writeHead(200, { 'Content-Type': MIME_BY_EXT[extname(filePath)] || 'application/octet-stream' })
    res.end(body)
  })
  await new Promise((resolveListen) => server.listen(0, '127.0.0.1', resolveListen))
  const address = server.address()
  return {
    base: `http://127.0.0.1:${address.port}`,
    close: () => new Promise((resolveClose) => server.close(resolveClose)),
  }
}

function docId(n) {
  return `doc_${String(n).padStart(32, '0')}`
}

function makeDoc(n, overrides = {}) {
  const id = overrides.id ?? docId(n)
  const category = 'category' in overrides ? overrides.category : 'passport'
  const state = overrides.state ?? 'ready'
  const review_state = overrides.review_state ?? (state === 'needs_review' ? 'pending' : 'reviewed')
  const display_name = 'display_name' in overrides ? overrides.display_name : `Document ${n}`
  const confirmations = overrides.confirmations ?? {
    category: state !== 'needs_review',
    issue_date: true,
    expiry_date: state !== 'needs_review',
    tax_year: category === 'tax_receipt',
  }
  const page_count = overrides.page_count ?? 1
  const textPages = overrides.textPages ?? [`Extracted text for ${display_name ?? id}.`]
  const detail = {
    id,
    state,
    review_state,
    version: overrides.version ?? 1,
    source_kind: overrides.source_kind ?? 'web',
    mime: overrides.mime ?? 'image/png',
    ciphertext_size: overrides.ciphertext_size ?? 2048,
    created_at: NOW,
    updated_at: NOW,
    deleted_at: overrides.deleted_at ?? null,
    last_error_code: overrides.last_error_code ?? null,
    has_text: overrides.has_text ?? (state !== 'processing' && state !== 'failed'),
    job_state: state === 'processing' ? 'running' : 'done',
    job_attempts: state === 'processing' ? 1 : 1,
    metadata: {
      display_name,
      category,
      tags: overrides.tags ?? ['personal'],
      issue_date: 'issue_date' in overrides ? overrides.issue_date : '2024-01-15',
      expiry_date:
        'expiry_date' in overrides
          ? overrides.expiry_date
          : category === 'tax_receipt' || category === 'other'
            ? null
            : '2027-06-30',
      tax_year: 'tax_year' in overrides ? overrides.tax_year : category === 'tax_receipt' ? 2025 : null,
      confirmations,
      reminders_enabled: overrides.reminders_enabled ?? true,
      confidence: state === 'needs_review' ? 0.55 : 0.96,
      category_confidence: state === 'needs_review' ? 0.55 : 0.96,
      ocr_confidence: state === 'failed' ? null : 0.94,
      needs_review: state === 'needs_review',
      reasons: overrides.reasons ?? (state === 'needs_review' ? ['low_category_confidence', 'ambiguous_date'] : []),
      candidates:
        overrides.candidates ??
        (state === 'needs_review'
          ? [
              { category: 'lease', score: 8 },
              { category: 'insurance', score: 6 },
            ]
          : []),
      rules_version: 'nm-rules-v1',
      ocr:
        state === 'failed' || state === 'processing'
          ? null
          : {
              backend: 'fake',
              mime: overrides.mime ?? 'image/png',
              page_count,
              truncated: false,
              elapsed_ms: 15,
              peak_rss_mb: 10,
              pages: [{ page_number: 1, source: 'vision', confidence: 0.94, char_count: 40, elapsed_ms: 15 }],
            },
    },
    _textPages: textPages,
    _raw: overrides.mime === 'application/pdf' ? PDF_BYTES : PNG_1X1,
  }
  return detail
}

function toListItem(doc, q) {
  const { _textPages, _raw, metadata, job_state: _jobState, job_attempts: _jobAttempts, ...summary } = doc
  const snippet = q
    ? {
        text: `Matched "${q}" in ${metadata.display_name ?? doc.id}`,
        source: 'text',
        phrase_match: true,
        matched_terms: q.toLowerCase().split(/\s+/).filter(Boolean),
        truncated_start: false,
        truncated_end: false,
      }
    : null
  return {
    ...summary,
    display_name: metadata.display_name,
    category: metadata.category,
    tags: metadata.tags,
    issue_date: metadata.issue_date,
    expiry_date: metadata.expiry_date,
    tax_year: metadata.tax_year,
    confirmations: metadata.confirmations,
    reminders_enabled: metadata.reminders_enabled,
    needs_review: metadata.needs_review,
    confidence: metadata.confidence,
    page_count: metadata.ocr?.page_count ?? null,
    snippet,
  }
}

function toSummaryJson(doc) {
  const { _textPages, _raw, metadata: _metadata, has_text: _hasText, job_state: _jobState, job_attempts: _jobAttempts, ...summary } = doc
  return summary
}

function toDetailJson(doc) {
  const { _textPages, _raw, ...detail } = doc
  return detail
}

function createVaultFixture(initialDocs) {
  const state = {
    readiness: 'ready',
    docs: new Map(initialDocs.map((d) => [d.id, d])),
    nextUploadNum: 9000,
    failConflictOnce: false,
    failUploadMimeOnce: false,
    failDetailGetOnce: false,
    requests: [],
    noStoreMissing: [],
  }
  return state
}

async function installVaultRoutes(page, base, vault) {
  const origin = new URL(base).origin
  await page.route('**/*', async (route) => {
    const req = route.request()
    const url = new URL(req.url())
    if (url.origin !== origin) return route.abort()

    if (url.pathname === '/api/services') {
      return route.fulfill({ json: { services: [], checked_at: NOW } })
    }

    if (!url.pathname.startsWith('/documents/api/')) {
      return route.continue()
    }

    vault.requests.push({ method: req.method(), path: url.pathname + url.search })

    const fulfillNoStore = (options) =>
      route.fulfill({
        ...options,
        headers: { 'Cache-Control': 'no-store', ...options.headers },
      })

    if (vault.readiness !== 'ready') {
      return fulfillNoStore({
        status: 503,
        json: {
          code: vault.readiness,
          detail: vault.readiness === 'setup_required' ? 'Vault setup is required.' : 'Vault key is unavailable.',
        },
      })
    }

    // POST /documents/api/documents (intake)
    if (url.pathname === '/documents/api/documents' && req.method() === 'POST') {
      assert.equal(url.searchParams.get('source'), 'web')
      if (vault.failUploadMimeOnce) {
        vault.failUploadMimeOnce = false
        return fulfillNoStore({
          status: 415,
          json: { code: 'mime_mismatch', detail: 'File content does not match declared media type.' },
        })
      }
      const id = docId(vault.nextUploadNum++)
      const mime = req.headers()['content-type'] || 'application/pdf'
      const created = makeDoc(vault.nextUploadNum, {
        id,
        state: 'processing',
        review_state: 'none',
        display_name: null,
        category: null,
        mime,
        has_text: false,
      })
      vault.docs.set(id, created)
      return fulfillNoStore({ status: 202, json: { id, status: 'processing' } })
    }

    // GET /documents/api/documents (list / search)
    if (url.pathname === '/documents/api/documents' && req.method() === 'GET') {
      const q = (url.searchParams.get('q') || '').trim()
      const category = url.searchParams.get('category') || ''
      const needsReview = url.searchParams.get('needs_review')
      const reviewState = url.searchParams.get('review_state')
      const docState = url.searchParams.get('state')
      const expiryWindow = url.searchParams.get('expiry_window')
      const taxYear = url.searchParams.get('tax_year')
      const trash = url.searchParams.get('trash') === 'true'
      const limit = Number(url.searchParams.get('limit') || '50')
      const offset = Number(url.searchParams.get('cursor') || '0')

      let matches = [...vault.docs.values()].filter((d) => (trash ? d.deleted_at !== null : d.deleted_at === null))
      if (category) matches = matches.filter((d) => d.metadata.category === category)
      if (needsReview === 'true') matches = matches.filter((d) => d.review_state === 'pending')
      if (reviewState) matches = matches.filter((d) => d.review_state === reviewState)
      if (docState) matches = matches.filter((d) => d.state === docState)
      if (expiryWindow) matches = matches.filter((d) => d.metadata.expiry_date !== null)
      if (taxYear) matches = matches.filter((d) => String(d.metadata.tax_year ?? '') === taxYear)
      if (q) {
        const terms = q.toLowerCase().split(/\s+/).filter(Boolean)
        matches = matches.filter((d) => {
          const hay = `${d.metadata.display_name ?? ''} ${d.metadata.tags.join(' ')} ${d._textPages.join(' ')}`.toLowerCase()
          return terms.every((t) => hay.includes(t))
        })
      }

      const slice = matches.slice(offset, offset + limit)
      const hasMore = offset + limit < matches.length
      return fulfillNoStore({
        status: 200,
        json: {
          items: slice.map((d) => toListItem(d, q)),
          limit,
          has_more: hasMore,
          next_cursor: hasMore ? String(offset + limit) : null,
          candidates_truncated: false,
        },
      })
    }

    // Trash restore & purge
    const trashMatch = /^\/documents\/api\/trash\/([^/]+)(\/restore)?$/.exec(url.pathname)
    if (trashMatch) {
      const id = decodeURIComponent(trashMatch[1])
      const doc = vault.docs.get(id)
      if (!doc) return fulfillNoStore({ status: 404, json: { code: 'document_not_found', detail: 'Document not found.' } })
      if (trashMatch[2] === '/restore' && req.method() === 'POST') {
        const body = req.postDataJSON()
        if (body.expected_version !== doc.version) {
          return fulfillNoStore({ status: 409, json: { code: 'version_conflict', detail: 'Document version conflict.' } })
        }
        doc.deleted_at = null
        doc.version += 1
        return fulfillNoStore({ status: 200, json: toSummaryJson(doc) })
      }
      if (!trashMatch[2] && req.method() === 'DELETE') {
        const body = req.postDataJSON()
        if (body.expected_version !== doc.version) {
          return fulfillNoStore({ status: 409, json: { code: 'version_conflict', detail: 'Document version conflict.' } })
        }
        if (body.confirmation !== `purge:${id}`) {
          return fulfillNoStore({ status: 422, json: { code: 'invalid_purge_confirmation', detail: 'Invalid confirmation.' } })
        }
        const purgedVersion = doc.version
        vault.docs.delete(id)
        return fulfillNoStore({
          status: 200,
          json: {
            document_id: id,
            purged_version: purgedVersion,
            purged_at: NOW,
            backup_notice:
              'Deleted from the live vault. Prior encrypted backup snapshots age out under the platform backup retention policy rather than being erased immediately.',
          },
        })
      }
    }

    // Detail, text, raw, patch, reprocess, trash
    const docMatch = /^\/documents\/api\/documents\/([^/]+)(?:\/(text|raw|reprocess))?$/.exec(url.pathname)
    if (docMatch) {
      const id = decodeURIComponent(docMatch[1])
      const sub = docMatch[2]
      const doc = vault.docs.get(id)
      if (!doc) return fulfillNoStore({ status: 404, json: { code: 'document_not_found', detail: 'Document not found.' } })

      if (!sub && req.method() === 'GET') {
        if (vault.failDetailGetOnce) {
          vault.failDetailGetOnce = false
          return fulfillNoStore({ status: 500, json: { code: 'internal', detail: 'Could not read the document.' } })
        }
        return fulfillNoStore({
          status: 200,
          headers: { ETag: `"v${doc.version}"` },
          json: toDetailJson(doc),
        })
      }

      if (sub === 'text' && req.method() === 'GET') {
        const pageParam = url.searchParams.get('page')
        const pageNum = pageParam ? Number(pageParam) : null
        const text =
          pageNum !== null
            ? (doc._textPages[pageNum - 1] ?? `Page ${pageNum} extracted text for ${doc.id}`)
            : doc._textPages.join('\n\n')
        return fulfillNoStore({
          status: 200,
          json: {
            document_id: doc.id,
            version: doc.version,
            page: pageNum,
            page_count: doc.metadata.ocr?.page_count ?? doc._textPages.length,
            offset: 0,
            limit: 20000,
            total_chars: text.length,
            returned_chars: text.length,
            has_more: false,
            next_offset: null,
            truncated: false,
            text,
          },
        })
      }

      if (sub === 'raw' && req.method() === 'GET') {
        return fulfillNoStore({
          status: 200,
          headers: {
            'Content-Type': doc.mime,
            'Content-Disposition': `attachment; filename="document-${doc.id}.${doc.mime === 'application/pdf' ? 'pdf' : 'png'}"`,
            'X-Content-Type-Options': 'nosniff',
            ETag: `"v${doc.version}"`,
          },
          body: doc._raw,
        })
      }

      if (!sub && req.method() === 'PATCH') {
        const body = req.postDataJSON()
        if (vault.failConflictOnce) {
          vault.failConflictOnce = false
          doc.version += 1
          doc.metadata.reminders_enabled = !doc.metadata.reminders_enabled
          return fulfillNoStore({
            status: 409,
            json: { code: 'version_conflict', detail: 'Document version conflict.' },
          })
        }
        if (body.expected_version !== doc.version) {
          return fulfillNoStore({
            status: 409,
            json: { code: 'version_conflict', detail: 'Document version conflict.' },
          })
        }
        if ('display_name' in body) doc.metadata.display_name = body.display_name
        if ('category' in body) {
          doc.metadata.category = body.category
          doc.metadata.confirmations.category = true
        }
        if ('tags' in body) doc.metadata.tags = body.tags
        if ('issue_date' in body) {
          doc.metadata.issue_date = body.issue_date
          doc.metadata.confirmations.issue_date = true
        }
        if ('expiry_date' in body) {
          doc.metadata.expiry_date = body.expiry_date
          doc.metadata.confirmations.expiry_date = true
        }
        if ('tax_year' in body) {
          doc.metadata.tax_year = body.tax_year
          doc.metadata.confirmations.tax_year = true
        }
        if ('reminders_enabled' in body) doc.metadata.reminders_enabled = body.reminders_enabled
        if ('confirmations' in body) {
          Object.assign(doc.metadata.confirmations, body.confirmations)
        }
        const stillUnconfirmed =
          !doc.metadata.category ||
          !doc.metadata.confirmations.category ||
          (doc.metadata.expiry_date !== null && !doc.metadata.confirmations.expiry_date) ||
          (doc.metadata.issue_date !== null && !doc.metadata.confirmations.issue_date) ||
          (doc.metadata.tax_year !== null && !doc.metadata.confirmations.tax_year)
        if (doc.state !== 'failed') {
          doc.state = stillUnconfirmed ? 'needs_review' : 'ready'
          doc.review_state = stillUnconfirmed ? 'pending' : 'reviewed'
          doc.metadata.needs_review = stillUnconfirmed
        }
        doc.version += 1
        return fulfillNoStore({
          status: 200,
          headers: { ETag: `"v${doc.version}"` },
          json: toDetailJson(doc),
        })
      }

      if (sub === 'reprocess' && req.method() === 'POST') {
        const body = req.postDataJSON()
        if (body.expected_version !== doc.version) {
          return fulfillNoStore({ status: 409, json: { code: 'version_conflict', detail: 'Document version conflict.' } })
        }
        doc.state = 'processing'
        doc.review_state = 'none'
        doc.job_state = 'pending'
        doc.job_attempts = 0
        doc.version += 1
        return fulfillNoStore({
          status: 202,
          json: {
            id: doc.id,
            state: doc.state,
            review_state: doc.review_state,
            version: doc.version,
            updated_at: doc.updated_at,
            job_state: doc.job_state,
            job_attempts: doc.job_attempts,
          },
        })
      }

      if (!sub && req.method() === 'DELETE') {
        const expected = Number(url.searchParams.get('expected_version'))
        if (expected !== doc.version) {
          return fulfillNoStore({ status: 409, json: { code: 'version_conflict', detail: 'Document version conflict.' } })
        }
        doc.deleted_at = NOW
        doc.version += 1
        return fulfillNoStore({ status: 200, json: toSummaryJson(doc) })
      }
    }

    return fulfillNoStore({ status: 404, json: { code: 'not_found', detail: 'Not found.' } })
  })
}

async function assertNoOverflowAndTargets(page, viewport, label) {
  await page.evaluate(() => document.fonts.ready)
  await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))))
  const minimum = viewport.width <= 400 ? 44 : 40
  const findings = await page.evaluate(({ minimum }) => {
    const excluded = '[hidden], [inert], [aria-hidden="true"], .sr-only, [data-base-ui-focus-guard], [data-dialog-edge]'
    const visible = (el) => {
      if (el.closest(excluded) || !el.getClientRects().length || getComputedStyle(el).visibility !== 'visible') return false
      const style = getComputedStyle(el)
      return !(
        style.position === 'absolute' &&
        el.clientWidth <= 1 &&
        el.clientHeight <= 1 &&
        (/^rect\((0|1)px, \1px, \1px, \1px\)$/.test(style.clip) || style.clipPath === 'inset(50%)')
      )
    }
    const root = [document.documentElement, document.body]
    const all = [...new Set([...root, ...document.querySelectorAll('*')])].filter(
      (el) => el instanceof HTMLElement && (root.includes(el) || visible(el)),
    )
    const boxes = all.filter(
      (el) =>
        root.includes(el) ||
        /^(auto|scroll|hidden|clip)$/.test(getComputedStyle(el).overflowX) ||
        el.matches('pre, table, td, th'),
    )
    const problems = []
    for (const el of boxes) {
      if (el.scrollWidth > el.clientWidth + 1) {
        problems.push(`horizontal overflow on ${el.localName}.${[...el.classList].join('.')}: ${el.scrollWidth} > ${el.clientWidth}`)
      }
      const before = el.scrollLeft
      el.scrollLeft = 10000
      if (el.scrollLeft !== before) {
        problems.push(`scrollLeft moved on ${el.localName}.${[...el.classList].join('.')}`)
      }
      el.scrollLeft = before
    }
    const controls = all.filter((el) => el.matches('main [data-ui]'))
    for (const el of controls) {
      const box = el.getBoundingClientRect()
      if (box.width < minimum - 0.5 || box.height < minimum - 0.5) {
        problems.push(`small target (${Math.round(box.width)}x${Math.round(box.height)} < ${minimum}) on ${el.textContent?.trim() || el.getAttribute('aria-label') || el.localName}`)
      }
    }
    return problems
  }, { minimum })
  assert.deepEqual(findings, [], `${label} (${viewport.width}px) layout/target issues`)
}

async function runCoreInteractions(browser, engine, base) {
  const longName = `UnbrokenDisplayName_${'X'.repeat(140)}`
  const longWord = `OCRTOKEN_${'Z'.repeat(220)}`
  const hundredPages = Array.from({ length: 100 }, (_, i) => `Page ${i + 1} synthetic content ${i === 1 ? 'marker-page-two' : ''}`)

  const fixtureDocs = [
    makeDoc(1, {
      display_name: 'Passport Renewal',
      category: 'passport',
      state: 'ready',
      mime: 'image/png',
      expiry_date: '2027-05-01',
      textPages: [`Passport renewal record ${longWord}`],
    }),
    makeDoc(2, {
      display_name: longName,
      category: 'lease',
      state: 'needs_review',
      review_state: 'pending',
      mime: 'application/pdf',
      page_count: 100,
      textPages: hundredPages,
      confirmations: { category: false, issue_date: true, expiry_date: false, tax_year: false },
    }),
    makeDoc(3, {
      display_name: 'Corrupt Scan',
      category: 'other',
      state: 'failed',
      review_state: 'pending',
      last_error_code: 'password_protected_pdf',
      mime: 'application/pdf',
      has_text: false,
      expiry_date: null,
    }),
    makeDoc(4, {
      display_name: null,
      category: null,
      state: 'processing',
      review_state: 'none',
      has_text: false,
      expiry_date: null,
    }),
    makeDoc(5, {
      display_name: 'Old Insurance Policy',
      category: 'insurance',
      state: 'ready',
      deleted_at: NOW,
    }),
  ]

  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, colorScheme: 'light', serviceWorkers: 'block' })
  await context.addInitScript(() => {
    const created = []
    const revoked = []
    const origCreate = URL.createObjectURL.bind(URL)
    const origRevoke = URL.revokeObjectURL.bind(URL)
    URL.createObjectURL = (blob) => {
      const url = origCreate(blob)
      created.push(url)
      return url
    }
    URL.revokeObjectURL = (url) => {
      revoked.push(url)
      return origRevoke(url)
    }
    window.__nmBlobAudit = { created, revoked }
  })

  const page = await context.newPage()
  const vault = createVaultFixture(fixtureDocs)
  await installVaultRoutes(page, base, vault)

  const noStoreViolations = []
  page.on('response', (res) => {
    const url = new URL(res.url())
    if (url.pathname.startsWith('/documents/api/')) {
      const cc = res.headers()['cache-control'] || ''
      if (!cc.toLowerCase().includes('no-store')) {
        noStoreViolations.push(`${url.pathname}: Cache-Control=${cc}`)
      }
    }
  })

  // 1. setup_required & key_unavailable fail only the list, inline; search and Upload stay
  vault.readiness = 'setup_required'
  await page.goto(`${base}/documents`)
  await page.getByRole('heading', { name: 'Documents', exact: true }).waitFor()
  await page.getByRole('alert').getByText('Set up the vault on the host.').waitFor()
  await page.getByRole('searchbox', { name: 'Search documents' }).waitFor()
  await page.getByRole('button', { name: 'Upload', exact: true }).waitFor()
  assert.equal(await page.getByText(/bin\/nm/).count(), 0, 'no host commands on the page')

  vault.readiness = 'key_unavailable'
  await page.getByRole('button', { name: 'Retry' }).click()
  await page.getByText('Unlock the vault on the host.').waitFor()

  // 2. Transition to ready vault
  vault.readiness = 'ready'
  await page.getByRole('button', { name: 'Retry' }).click()
  await page.getByText('Passport Renewal').waitFor()
  await page.getByText('OCR failed').waitFor()
  assert.equal(await page.getByRole('alert').count(), 0, 'a loaded list shows no failure')

  // Verify no OCR excerpt appears in list by default and no tax packet UI exists
  const bodyTextDefault = await page.locator('main').innerText()
  assert.ok(!bodyTextDefault.includes(longWord), 'OCR text must not appear in list without search')
  assert.ok(!/tax packet/i.test(bodyTextDefault), 'no tax packet UI in R3')

  // 3. URL filters & exact all-word search
  await page.keyboard.press('/')
  const searchBox = page.getByRole('searchbox', { name: 'Search documents' })
  await searchBox.and(page.locator(':focus')).waitFor()
  await searchBox.fill('renewal')
  await page.waitForFunction(() => new URL(location.href).searchParams.get('q') === 'renewal')
  await page.getByText('Matched "renewal"').waitFor()

  // No-result search state
  await searchBox.fill('nonexistenttermxyz')
  await page.getByText('No documents match.').waitFor()
  await page.getByRole('button', { name: 'Clear filters' }).click()
  await page.getByText('Passport Renewal').waitFor()

  // Options keyboard open + Escape returns focus to trigger
  const filterBtn = page.getByRole('button', { name: /^options/i })
  await filterBtn.click()
  await page.getByRole('button', { name: 'done' }).waitFor()
  await page.keyboard.press('Escape')
  await filterBtn.and(page.locator(':focus')).waitFor()

  // 4. Open first doc -> object URL created -> Hide preview revokes -> Show -> Switch -> Escape revokes
  await page.getByRole('link', { name: /Passport Renewal/ }).click()
  await page.getByRole('heading', { level: 2, name: 'Passport Renewal' }).waitFor()
  await page.waitForFunction(() => window.__nmBlobAudit.created.length === 1)
  // The selected document shows its fields, facts, and text directly: no Details toggle or section picker.
  assert.equal(await page.getByRole('button', { name: 'Details' }).count(), 0, 'no Details toggle')
  await page.getByLabel('Display name').waitFor()
  await page.getByRole('region', { name: 'Info' }).getByText('v1', { exact: true }).waitFor()
  await page.getByRole('region', { name: 'Extracted text' }).waitFor()
  await page.getByRole('button', { name: 'Hide preview' }).click()
  await page.waitForFunction(() => window.__nmBlobAudit.revoked.length === 1)
  await page.getByRole('button', { name: 'Show preview' }).click()
  await page.waitForFunction(() => window.__nmBlobAudit.created.length === 2)

  // 5. Stale edit conflict (409) whose reload fails: the draft survives, Save cannot resend the stale version, and the
  // Retry by the Edit error repeats only the read. That read shows v2 and an explicit save writes the draft to v2.
  vault.failConflictOnce = true
  vault.failDetailGetOnce = true
  const passportPath = `/documents/api/documents/${docId(1)}`
  const passportCalls = (method) => vault.requests.filter((r) => r.method === method && r.path === passportPath).length
  const nameInput = page.getByLabel('Display name')
  const saveButton = page.getByRole('button', { name: 'Save changes' })
  await nameInput.fill('Passport Renewal Draft Preserved')
  await saveButton.click()
  await page.getByRole('alert').getByText('Changed on the server and could not be reloaded.').waitFor()
  assert.equal(await nameInput.inputValue(), 'Passport Renewal Draft Preserved', 'draft must survive a failed reload')
  assert.equal(await saveButton.isDisabled(), true, 'Save must not resend the known-stale version')
  const [patchesBefore, getsBefore] = [passportCalls('PATCH'), passportCalls('GET')]
  await page.getByRole('button', { name: 'Retry save' }).click()
  await page.getByText(/Changed to v2/i).waitFor()
  assert.equal(passportCalls('PATCH'), patchesBefore, 'Retry sends no PATCH')
  assert.equal(passportCalls('GET'), getsBefore + 1, 'Retry repeats only the read')
  assert.equal(await nameInput.inputValue(), 'Passport Renewal Draft Preserved', 'draft must be preserved on 409')
  await page.getByRole('button', { name: 'Save my draft to v2' }).click()
  await page.getByRole('heading', { level: 2, name: 'Passport Renewal Draft Preserved' }).waitFor()

  // 6. Switch to 100-page PDF doc (revokes doc 1 object URL, creates doc 2 object URL) + confirm fields + page 2 text
  await page.getByRole('link', { name: new RegExp(longName.slice(0, 24)) }).click()
  await page.waitForFunction(() => window.__nmBlobAudit.created.length === 3 && window.__nmBlobAudit.revoked.length === 2)
  await page.getByRole('region', { name: 'Review' }).getByText('Needs review').waitFor()
  await page.getByRole('button', { name: 'Confirm all' }).click()
  await page.getByRole('button', { name: 'Confirm all' }).waitFor({ state: 'detached' })
  await page.locator('pre').getByText(/marker-page-two/).waitFor()
  await assertNoOverflowAndTargets(page, { width: 1440, height: 900 }, `${engine} detail-100p-long`)

  // Close panel with Escape -> revokes active object URL and returns focus to row
  await page.keyboard.press('Escape')
  await page.waitForFunction(() => window.__nmBlobAudit.revoked.length === 3)
  assert.equal(
    await page.evaluate(() => window.__nmBlobAudit.created.length === window.__nmBlobAudit.revoked.length),
    true,
    'every created object URL must be revoked on close',
  )

  // 7. 10-file upload + >10 overflow (12 files selected -> 10 queued + 2 dropped, 1 server refusal, 1 empty rejection)
  vault.failUploadMimeOnce = true
  const uploadFiles = Array.from({ length: 12 }, (_, idx) => ({
    name: idx === 1 ? 'empty.pdf' : `scan-${idx + 1}.pdf`,
    mimeType: 'application/pdf',
    buffer: idx === 1 ? Buffer.alloc(0) : PDF_BYTES,
  }))
  await page.locator('input[type="file"]').setInputFiles(uploadFiles)
  await page.getByText('2 files were not added: at most 10 per upload.').waitFor()
  await page.getByText('File contents do not match the declared file type.').waitFor()
  await page.getByText(/Empty file \(0 B\)/).waitFor()
  const uploadText = await page.locator('.documents-uploads').innerText()
  assert.ok(!/\b\d{1,3}%/.test(uploadText), 'upload status must be state-based with no fake percentage')
  await page.getByRole('button', { name: 'Clear uploads' }).click()
  await page.locator('.documents-uploads').waitFor({ state: 'detached' })

  // 8. Trash view (from Options) -> permanent purge confirmation dialog (danger intent, backup aging, Escape, token gate)
  const openView = async (name) => {
    await page.getByRole('button', { name: /^options/i }).click()
    const radio = page.getByRole('radio', { name, exact: true })
    await radio.click()
    await radio.and(page.locator(':checked')).waitFor()
    await page.getByRole('button', { name: 'done' }).click()
  }
  await openView('Trash')
  await page.waitForFunction(() => new URL(location.href).searchParams.get('trash') === 'true')
  await page.getByRole('link', { name: /Old Insurance Policy/ }).click()
  await page.getByRole('heading', { level: 2, name: 'Old Insurance Policy' }).waitFor()
  const purgeOpener = page.getByRole('button', { name: 'Delete permanently…' })
  await purgeOpener.click()
  const dialog = page.getByRole('dialog', { name: 'Delete document permanently?' })
  await dialog.waitFor()
  await dialog.getByText(/30-set retention/).waitFor()
  // Cancel gets initial focus for danger dialogs
  await dialog.getByRole('button', { name: 'cancel' }).and(page.locator(':focus')).waitFor()
  // Cmd/Ctrl+K must NOT open palette while modal dialog is open
  const modK = await page.evaluate(() => (/Mac|iPhone|iPad/.test(navigator.platform) ? 'Meta+k' : 'Control+k'))
  await page.keyboard.press(modK)
  await dialog.getByRole('button', { name: 'cancel' }).and(page.locator(':focus')).waitFor()
  // Escape closes dialog and restores focus to opener
  await page.keyboard.press('Escape')
  await dialog.waitFor({ state: 'hidden' })
  await purgeOpener.and(page.locator(':focus')).waitFor()

  // Reopen and complete purge with exact confirmation token. The first purge meets a newer version and its reload
  // fails: the dialog's Retry repeats only the read, and only a second explicit purge deletes.
  const insurance = vault.docs.get(docId(5))
  insurance.version += 1
  vault.failDetailGetOnce = true
  const purgeWrites = () => vault.requests.filter((r) => r.method === 'DELETE' && r.path.startsWith('/documents/api/trash/')).length
  await purgeOpener.click()
  await dialog.waitFor()
  const confirmBtn = dialog.getByRole('button', { name: 'Delete permanently', exact: true })
  assert.equal(await confirmBtn.isDisabled(), true, 'purge button disabled before confirmation token')
  await dialog.getByLabel(/Type purge:/).fill(`purge:${docId(5)}`)
  assert.equal(await confirmBtn.isDisabled(), false, 'purge button enabled with exact confirmation token')
  await confirmBtn.click()
  await dialog.getByRole('alert').getByText('Changed on the server and could not be reloaded.').waitFor()
  assert.equal(await confirmBtn.isDisabled(), true, 'purge must not resend the known-stale version')
  await dialog.getByRole('button', { name: 'Retry delete permanently' }).click()
  await dialog.getByRole('alert').getByText(`Changed to v${insurance.version} on the server.`).waitFor()
  assert.equal(purgeWrites(), 1, 'retrying the read sends no purge')
  await confirmBtn.click()
  await dialog.waitFor({ state: 'hidden' })
  await page.getByText('Trash is empty.').waitFor()

  // 9. Back to Documents, move a document to trash, then restore it from Trash
  await page.getByRole('button', { name: 'Back to documents' }).click()
  await page.waitForFunction(() => !new URL(location.href).searchParams.get('trash'))
  await page.getByRole('link', { name: /Corrupt Scan/ }).click()
  await page.getByRole('heading', { level: 2, name: 'Corrupt Scan' }).waitFor()
  await page.getByRole('button', { name: 'Move to trash' }).click()
  await page.getByText('Moved to trash.').waitFor()
  await openView('Trash')
  await page.getByRole('link', { name: /Corrupt Scan/ }).click()
  await page.getByRole('heading', { level: 2, name: 'Corrupt Scan' }).waitFor()
  // Restore meets a newer version and its reload fails: the problem shows by Restore, its Retry
  // repeats only the read. After the read succeeds no recovery Retry remains: only the regular Restore writes again.
  const scan = vault.docs.get(docId(3))
  scan.version += 1
  vault.failDetailGetOnce = true
  const restoreWrites = () => vault.requests.filter((r) => r.method === 'POST' && r.path.endsWith('/restore')).length
  await page.getByRole('button', { name: 'Restore', exact: true }).click()
  await page.getByRole('alert').getByText('Changed on the server and could not be reloaded.').waitFor()
  assert.equal(restoreWrites(), 1, 'a conflicted restore is not resent')
  await page.getByRole('button', { name: 'Retry restore' }).click()
  await page.getByRole('alert').getByText(`Changed to v${scan.version} on the server.`).waitFor()
  assert.equal(restoreWrites(), 1, 'retrying the read sends no write')
  assert.equal(await page.getByRole('button', { name: /^Retry/ }).count(), 0, 'no recovery Retry remains after a successful read')
  await page.getByRole('button', { name: 'Restore', exact: true }).click()
  await page.getByText('Trash is empty.').waitFor()
  assert.equal(restoreWrites(), 2, 'only the regular Restore restores on the current version')

  // Verify no persistent browser storage was written and all responses were no-store
  const storageKeys = await page.evaluate(() => [Object.keys(localStorage), Object.keys(sessionStorage)])
  assert.deepEqual(storageKeys, [[], []], 'documents must write nothing to localStorage or sessionStorage')
  assert.deepEqual(noStoreViolations, [], 'every documents API response must carry Cache-Control: no-store')

  await context.close()
}

async function runPaginationAndResponsiveMatrix(browser, engine, base) {
  // 500-document fixture for pagination (50 per page) + 390/1440/1920 light/dark overflow & target checks
  const docs500 = Array.from({ length: 500 }, (_, i) =>
    makeDoc(i + 1, {
      display_name: i === 0 ? `LongRecord_${'A'.repeat(120)}` : `Vault Record ${i + 1}`,
      category: i % 2 === 0 ? 'passport' : 'tax_receipt',
      state: i === 1 ? 'needs_review' : 'ready',
      textPages: [`Body ${i + 1} ${'W'.repeat(180)}`],
    }),
  )

  const viewports = [
    { width: 390, height: 844, phone: true },
    { width: 1440, height: 900, phone: false },
    { width: 1920, height: 1080, phone: false },
  ]

  for (const theme of ['light', 'dark']) {
    for (const vp of viewports) {
      const context = await browser.newContext({
        viewport: { width: vp.width, height: vp.height },
        colorScheme: theme,
        hasTouch: vp.phone,
        isMobile: vp.phone,
        serviceWorkers: 'block',
        reducedMotion: 'reduce',
      })
      const page = await context.newPage()
      const vault = createVaultFixture(docs500)
      await installVaultRoutes(page, base, vault)
      await page.goto(`${base}/documents`)
      await page.waitForFunction(() => document.querySelectorAll('.list-column .row').length === 50)
      await assertNoOverflowAndTargets(page, vp, `${engine}-${theme}-list`)

      // Load second page on 1440 light to prove pagination works across 500 records
      if (theme === 'light' && vp.width === 1440) {
        await page.getByRole('button', { name: 'Show more documents' }).click()
        await page.waitForFunction(() => document.querySelectorAll('.list-column .row').length === 100)
      }

      // Open detail (full-screen sheet on 390 phone, side panel on 1440/1920)
      await page.locator('.list-column .row a').first().click()
      await page.locator('.detail-panel h2').waitFor()
      await assertNoOverflowAndTargets(page, vp, `${engine}-${theme}-detail`)

      if (vp.phone) {
        // Phone back button returns focus to selected row
        await page.getByRole('button', { name: 'documents', exact: true }).click()
        await page.locator('.detail-panel').waitFor({ state: 'hidden' })
        await page.locator('.list-column .row a').first().and(page.locator(':focus')).waitFor()
      }

      await context.close()
    }
  }
}

async function runEmptyState(browser, engine, base) {
  const context = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true, serviceWorkers: 'block' })
  const page = await context.newPage()
  const vault = createVaultFixture([])
  await installVaultRoutes(page, base, vault)
  await page.goto(`${base}/documents`)
  await page.getByText('No documents yet.').waitFor()
  await assertNoOverflowAndTargets(page, { width: 390, height: 844 }, `${engine}-empty-phone`)
  await context.close()
}

const explicitBase = process.argv[2]
const server = explicitBase ? null : await startStaticDist(new URL('../dist', import.meta.url).pathname)
const base = explicitBase || server.base
const engines = [
  ['chromium', chromium],
  ['webkit', webkit],
].filter(([name]) => !process.env.SWEEP_BROWSER || name === process.env.SWEEP_BROWSER)
assert.ok(engines.length > 0, `SWEEP_BROWSER must be chromium or webkit, not ${process.env.SWEEP_BROWSER}`)

try {
  for (const [name, launcher] of engines) {
    const browser = await launcher.launch()
    try {
      await runCoreInteractions(browser, name, base)
      await runPaginationAndResponsiveMatrix(browser, name, base)
      await runEmptyState(browser, name, base)
      console.log(`PASS ${name} documents vault check`)
    } finally {
      await browser.close()
    }
  }
} finally {
  await server?.close()
}
