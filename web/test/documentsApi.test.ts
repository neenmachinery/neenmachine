import { afterEach, expect, test } from 'bun:test'
import {
  DocumentsApiError,
  documentRawUrl,
  fetchDocumentRawBlob,
  fetchVaultHealth,
  getDocument,
  getDocumentText,
  getTaxSummary,
  isNotReadyError,
  isVersionConflictError,
  listDocuments,
  parseTaxExportFrameError,
  patchDocument,
  purgeDocument,
  reprocessDocument,
  restoreDocument,
  taxExportUrl,
  trashDocument,
  uploadDocument,
} from '../src/pages/documentsApi'
import {
  MAX_TAX_YEAR,
  MAX_UPLOAD_BYTES,
  MIN_TAX_YEAR,
  type DocumentDetail,
  type DocumentListItem,
  type DocumentUrlFilters,
  type TaxYearSummary,
  buildCorrectionPatch,
  clientUploadHint,
  countActiveFilters,
  defaultTaxYear,
  describeConflictChanges,
  documentTitle,
  draftFromDetail,
  filterParamChanges,
  filtersToApiParams,
  parseTaxYearParam,
  parseUrlFilters,
  validateTaxYearInput,
} from '../src/pages/documentsTypes'

const realFetch = globalThis.fetch
afterEach(() => {
  globalThis.fetch = realFetch
})

const DOC_ID = 'doc_0123456789abcdef0123456789abcdef'
const NOW = '2026-12-21T10:00:00Z'

const baseConfirmations = {
  category: true,
  issue_date: true,
  expiry_date: false,
  tax_year: false,
}

const sampleListItem: DocumentListItem = {
  id: DOC_ID,
  state: 'needs_review',
  review_state: 'pending',
  version: 2,
  source_kind: 'web',
  mime: 'application/pdf',
  ciphertext_size: 4096,
  created_at: NOW,
  updated_at: NOW,
  deleted_at: null,
  last_error_code: null,
  has_text: true,
  display_name: 'Lease Agreement',
  category: 'lease',
  tags: ['housing'],
  issue_date: '2025-01-01',
  expiry_date: '2026-12-31',
  tax_year: null,
  confirmations: baseConfirmations,
  reminders_enabled: true,
  needs_review: true,
  confidence: 0.72,
  page_count: 3,
  snippet: null,
}

const sampleDetail: DocumentDetail = {
  id: DOC_ID,
  state: 'needs_review',
  review_state: 'pending',
  version: 2,
  source_kind: 'web',
  mime: 'application/pdf',
  ciphertext_size: 4096,
  created_at: NOW,
  updated_at: NOW,
  deleted_at: null,
  last_error_code: null,
  has_text: true,
  job_state: 'done',
  job_attempts: 1,
  metadata: {
    display_name: 'Lease Agreement',
    category: 'lease',
    tags: ['housing'],
    issue_date: '2025-01-01',
    expiry_date: '2026-12-31',
    tax_year: null,
    confirmations: baseConfirmations,
    reminders_enabled: true,
    confidence: 0.72,
    category_confidence: 0.85,
    ocr_confidence: 0.91,
    needs_review: true,
    reasons: ['ambiguous_date'],
    candidates: [
      { category: 'lease', score: 9 },
      { category: 'other', score: 2 },
    ],
    rules_version: 'nm-rules-v1',
    ocr: {
      backend: 'fake',
      mime: 'application/pdf',
      page_count: 3,
      truncated: false,
      elapsed_ms: 42,
      peak_rss_mb: 12,
      pages: [
        { page_number: 1, source: 'pdf_text', confidence: 0.91, char_count: 120, elapsed_ms: 14 },
      ],
    },
  },
}

function mockFetch(
  handler: (input: string, init: RequestInit | undefined) => Response | Promise<Response>,
) {
  globalThis.fetch = (async (input: string | URL | Request, init?: RequestInit) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
    return handler(url, init)
  }) as typeof fetch
}

test('fetchVaultHealth validates readiness payloads and uses no-store', async () => {
  for (const readiness of ['ready', 'setup_required', 'key_unavailable'] as const) {
    mockFetch((url, init) => {
      expect(url).toBe('/documents/healthz')
      expect(init?.cache).toBe('no-store')
      return Response.json({ status: 'ok', readiness })
    })
    expect(await fetchVaultHealth()).toEqual({ status: 'ok', readiness })
  }

  mockFetch(() => new Response('<html>not json</html>', { status: 200, headers: { 'content-type': 'text/html' } }))
  await expect(fetchVaultHealth()).rejects.toBeInstanceOf(DocumentsApiError)

  mockFetch(() => Response.json({ status: 'ok', readiness: 'bogus' }))
  await expect(fetchVaultHealth()).rejects.toBeInstanceOf(DocumentsApiError)
})

test('listDocuments encodes structured URL filters and search query with no-store', async () => {
  const filters: DocumentUrlFilters = {
    q: 'pet clause',
    category: 'lease',
    review: 'needs_review',
    expiry: 'within_30d',
    taxYear: '',
    trash: false,
  }
  const page = {
    items: [
      {
        ...sampleListItem,
        snippet: {
          text: 'pet clause applies',
          source: 'text' as const,
          phrase_match: true,
          matched_terms: ['pet', 'clause'],
          truncated_start: false,
          truncated_end: false,
        },
      },
    ],
    limit: 50,
    has_more: true,
    next_cursor: 'cursor_abc',
    candidates_truncated: false,
  }
  mockFetch((url, init) => {
    expect(init?.cache).toBe('no-store')
    const parsed = new URL(url, 'http://127.0.0.1')
    expect(parsed.pathname).toBe('/documents/api/documents')
    expect(parsed.searchParams.get('q')).toBe('pet clause')
    expect(parsed.searchParams.get('category')).toBe('lease')
    expect(parsed.searchParams.get('needs_review')).toBe('true')
    expect(parsed.searchParams.get('expiry_window')).toBe('within_30d')
    expect(parsed.searchParams.get('cursor')).toBe('cursor_prev')
    expect(parsed.searchParams.get('trash')).toBeNull()
    return Response.json(page)
  })
  expect(await listDocuments(filters, { cursor: 'cursor_prev' })).toEqual(page)
})

test('listDocuments maps 503 setup_required and key_unavailable to typed not-ready errors', async () => {
  for (const code of ['setup_required', 'key_unavailable', 'vault_corrupted']) {
    mockFetch(() => Response.json({ code, detail: 'Vault unavailable.' }, { status: 503 }))
    let caught: unknown
    try {
      await listDocuments(parseUrlFilters(new URLSearchParams()))
    } catch (err) {
      caught = err
    }
    expect(isNotReadyError(caught)).toBe(true)
    expect((caught as DocumentsApiError).status).toBe(503)
    expect((caught as DocumentsApiError).code).toBe(code)
  }
})

test('getDocument and getDocumentText validate responses and query params', async () => {
  mockFetch((url, init) => {
    expect(url).toBe(`/documents/api/documents/${DOC_ID}`)
    expect(init?.cache).toBe('no-store')
    return Response.json(sampleDetail)
  })
  expect(await getDocument(DOC_ID)).toEqual(sampleDetail)

  const range = {
    document_id: DOC_ID,
    version: 2,
    page: 2,
    page_count: 100,
    offset: 1000,
    limit: 20000,
    total_chars: 50000,
    returned_chars: 20000,
    has_more: true,
    next_offset: 21000,
    truncated: false,
    text: 'Page two content',
  }
  mockFetch((url, init) => {
    expect(init?.cache).toBe('no-store')
    const parsed = new URL(url, 'http://127.0.0.1')
    expect(parsed.pathname).toBe(`/documents/api/documents/${DOC_ID}/text`)
    expect(parsed.searchParams.get('page')).toBe('2')
    expect(parsed.searchParams.get('offset')).toBe('1000')
    expect(parsed.searchParams.get('limit')).toBe('20000')
    return Response.json(range)
  })
  expect(await getDocumentText(DOC_ID, { page: 2, offset: 1000, limit: 20000 })).toEqual(range)
})

test('fetchDocumentRawBlob validates MIME and uses no-store', async () => {
  expect(documentRawUrl(DOC_ID)).toBe(`/documents/api/documents/${DOC_ID}/raw`)
  mockFetch((url, init) => {
    expect(url).toBe(`/documents/api/documents/${DOC_ID}/raw`)
    expect(init?.cache).toBe('no-store')
    return new Response(new Uint8Array([0x25, 0x50, 0x44, 0x46]), {
      status: 200,
      headers: { 'content-type': 'application/pdf', 'cache-control': 'no-store' },
    })
  })
  const raw = await fetchDocumentRawBlob(DOC_ID)
  expect(raw.mime).toBe('application/pdf')
  expect(raw.blob.size).toBe(4)

  mockFetch(() => new Response('text', { status: 200, headers: { 'content-type': 'text/html' } }))
  await expect(fetchDocumentRawBlob(DOC_ID)).rejects.toMatchObject({ code: 'unsupported_mime' })
})

test('uploadDocument sends raw bytes with allowlisted Content-Type and source=web', async () => {
  const bytes = new Blob([new Uint8Array([1, 2, 3, 4])], { type: 'image/png' })
  mockFetch((url, init) => {
    expect(init?.method).toBe('POST')
    expect(init?.cache).toBe('no-store')
    expect((init?.headers as Record<string, string>)['Content-Type']).toBe('image/png')
    expect(init?.body).toBe(bytes)
    const parsed = new URL(url, 'http://127.0.0.1')
    expect(parsed.pathname).toBe('/documents/api/documents')
    expect(parsed.searchParams.get('source')).toBe('web')
    expect(parsed.searchParams.get('external_id')).toBe('web-test-1')
    return Response.json({ id: DOC_ID, status: 'processing' }, { status: 202 })
  })
  expect(await uploadDocument(bytes, { mime: 'image/png', externalId: 'web-test-1' })).toEqual({
    id: DOC_ID,
    status: 'processing',
  })
})

test('patchDocument sends If-Match and expected_version and detects 409 version conflicts', async () => {
  const updated = { ...sampleDetail, version: 3 }
  mockFetch((url, init) => {
    expect(url).toBe(`/documents/api/documents/${DOC_ID}`)
    expect(init?.method).toBe('PATCH')
    expect((init?.headers as Record<string, string>)['If-Match']).toBe('"v2"')
    expect(JSON.parse(String(init?.body))).toEqual({
      expected_version: 2,
      display_name: 'Updated Lease',
    })
    return Response.json(updated)
  })
  expect(await patchDocument(DOC_ID, 2, { display_name: 'Updated Lease' })).toEqual(updated)

  mockFetch(() => Response.json({ code: 'version_conflict', detail: 'Document version conflict.' }, { status: 409 }))
  let caught: unknown
  try {
    await patchDocument(DOC_ID, 2, { display_name: 'Stale' })
  } catch (err) {
    caught = err
  }
  expect(isVersionConflictError(caught)).toBe(true)

  // Only code `version_conflict` maps to edit conflict; other typed 409s are preserved.
  for (const [code, expectedMessage] of [
    ['document_trashed', 'Restore this document from trash before editing or reprocessing it.'],
    ['document_not_trashed', 'This document is not in trash.'],
    ['document_already_trashed', 'This document is already in trash.'],
    ['document_processing', 'This document is already processing locally.'],
  ] as const) {
    mockFetch(() => Response.json({ code, detail: 'Raw detail.' }, { status: 409 }))
    let typed409: unknown
    try {
      await patchDocument(DOC_ID, 2, { display_name: 'Other 409' })
    } catch (err) {
      typed409 = err
    }
    expect(typed409).toBeInstanceOf(DocumentsApiError)
    expect((typed409 as DocumentsApiError).status).toBe(409)
    expect((typed409 as DocumentsApiError).code).toBe(code)
    expect((typed409 as DocumentsApiError).message).toBe(expectedMessage)
    expect(isVersionConflictError(typed409)).toBe(false)
  }

  // Non-JSON 409 also does not falsely map to version_conflict.
  mockFetch(() => new Response('Conflict', { status: 409 }))
  let plain409: unknown
  try {
    await patchDocument(DOC_ID, 2, { display_name: 'Plain 409' })
  } catch (err) {
    plain409 = err
  }
  expect(plain409).toBeInstanceOf(DocumentsApiError)
  expect((plain409 as DocumentsApiError).status).toBe(409)
  expect((plain409 as DocumentsApiError).code).toBe('http_409')
  expect(isVersionConflictError(plain409)).toBe(false)
})

test('reprocess, trash, restore, and purge follow exact R2 routes and CAS contracts', async () => {
  mockFetch((url, init) => {
    expect(url).toBe(`/documents/api/documents/${DOC_ID}/reprocess`)
    expect(init?.method).toBe('POST')
    expect((init?.headers as Record<string, string>)['If-Match']).toBe('"v2"')
    expect(JSON.parse(String(init?.body))).toEqual({ expected_version: 2 })
    return Response.json(
      { id: DOC_ID, state: 'processing', review_state: 'none', version: 3, updated_at: NOW, job_state: 'pending', job_attempts: 0 },
      { status: 202 },
    )
  })
  const reprocessed = await reprocessDocument(DOC_ID, 2)
  expect(reprocessed.state).toBe('processing')
  expect(reprocessed.version).toBe(3)

  const trashedSummary = {
    id: DOC_ID,
    state: 'ready' as const,
    review_state: 'reviewed' as const,
    version: 4,
    source_kind: 'web',
    mime: 'application/pdf',
    ciphertext_size: 4096,
    created_at: NOW,
    updated_at: NOW,
    deleted_at: NOW,
    last_error_code: null,
  }
  mockFetch((url, init) => {
    expect(url).toBe(`/documents/api/documents/${DOC_ID}?expected_version=3`)
    expect(init?.method).toBe('DELETE')
    expect((init?.headers as Record<string, string>)['If-Match']).toBe('"v3"')
    return Response.json(trashedSummary)
  })
  expect(await trashDocument(DOC_ID, 3)).toEqual(trashedSummary)

  const restoredSummary = { ...trashedSummary, version: 5, deleted_at: null }
  mockFetch((url, init) => {
    expect(url).toBe(`/documents/api/trash/${DOC_ID}/restore`)
    expect(init?.method).toBe('POST')
    expect((init?.headers as Record<string, string>)['If-Match']).toBe('"v4"')
    expect(JSON.parse(String(init?.body))).toEqual({ expected_version: 4 })
    return Response.json(restoredSummary)
  })
  expect(await restoreDocument(DOC_ID, 4)).toEqual(restoredSummary)

  const purgeReceipt = {
    document_id: DOC_ID,
    purged_version: 4,
    purged_at: NOW,
    backup_notice: 'Deleted from the live vault. Prior encrypted backup snapshots age out.',
  }
  mockFetch((url, init) => {
    expect(url).toBe(`/documents/api/trash/${DOC_ID}`)
    expect(init?.method).toBe('DELETE')
    expect((init?.headers as Record<string, string>)['If-Match']).toBe('"v4"')
    expect(JSON.parse(String(init?.body))).toEqual({
      expected_version: 4,
      confirmation: `purge:${DOC_ID}`,
    })
    return Response.json(purgeReceipt)
  })
  expect(await purgeDocument(DOC_ID, 4, `purge:${DOC_ID}`)).toEqual(purgeReceipt)
})

test('URL filter parsing, API serialization, and client upload hints enforce boundaries', () => {
  const parsed = parseUrlFilters(
    new URLSearchParams('q=passport&category=passport&review=needs_review&expiry=within_90d&tax_year=2025&trash=true'),
  )
  expect(parsed).toEqual({
    q: 'passport',
    category: 'passport',
    review: 'needs_review',
    expiry: 'within_90d',
    taxYear: '2025',
    trash: true,
  })
  expect(countActiveFilters(parsed)).toBe(4)
  const apiParams = filtersToApiParams(parsed)
  expect(apiParams.get('q')).toBe('passport')
  expect(apiParams.get('category')).toBe('passport')
  expect(apiParams.get('needs_review')).toBe('true')
  expect(apiParams.get('expiry_window')).toBe('within_90d')
  expect(apiParams.get('tax_year')).toBe('2025')
  expect(apiParams.get('trash')).toBe('true')

  expect(filterParamChanges({ category: '', trash: false })).toEqual({ category: null, trash: null })

  expect(clientUploadHint({ name: 'empty.pdf', type: 'application/pdf', size: 0 }).rejection?.code).toBe('empty_document')
  expect(clientUploadHint({ name: 'huge.pdf', type: 'application/pdf', size: MAX_UPLOAD_BYTES + 1 }).rejection?.code).toBe('file_too_large')
  expect(clientUploadHint({ name: 'notes.txt', type: 'text/plain', size: 12 }).rejection?.code).toBe('unsupported_mime')
  expect(clientUploadHint({ name: 'photo.HEIC', type: '', size: 1024 })).toEqual({ mime: 'image/heic', rejection: null })
})

test('correction patch validates combinations, auto-clears incompatible fields, and describes conflicts', () => {
  const draft = draftFromDetail(sampleDetail)
  expect(buildCorrectionPatch(sampleDetail, draft)).toEqual({ patch: null, error: null })

  // Switching from lease (has expiry_date) to tax_receipt clears expiry_date and permits tax_year.
  const toTax = buildCorrectionPatch(sampleDetail, {
    ...draft,
    category: 'tax_receipt',
    taxYear: '2025',
  })
  expect(toTax.error).toBeNull()
  expect(toTax.patch).toEqual({
    category: 'tax_receipt',
    expiry_date: null,
    tax_year: 2025,
  })

  // Expiry before issue is rejected before sending.
  const badDates = buildCorrectionPatch(sampleDetail, {
    ...draft,
    issueDate: '2026-06-01',
    expiryDate: '2026-01-01',
  })
  expect(badDates.patch).toBeNull()
  expect(badDates.error).toContain('Expiry date')

  // Conflict description names changed server fields.
  const latest: DocumentDetail = {
    ...sampleDetail,
    version: 3,
    state: 'ready',
    metadata: {
      ...sampleDetail.metadata,
      display_name: 'Renamed on Server',
      reminders_enabled: false,
    },
  }
  expect(describeConflictChanges(sampleDetail, latest)).toEqual([
    'status (ready)',
    'display name',
    'reminders',
  ])

  // documentTitle falls back to category + opaque short id without filenames or numbers.
  expect(documentTitle({ id: DOC_ID, display_name: null, category: 'passport' })).toBe('Passport · 01234567')
  expect(documentTitle({ id: DOC_ID, display_name: null, category: null })).toBe('Document · 01234567')
})

test('getTaxSummary encodes bucket/offset/limit with no-store and tax URL helpers validate bounds', async () => {
  const summary: TaxYearSummary = {
    tax_year: 2025,
    scope_notice: 'Lists documents assigned to this year in the local vault.',
    counts: { included: 1, needs_review: 1, unassigned: 3 },
    has_review_gaps: true,
    export_requires_acknowledgement: true,
    limit: 2,
    included: [],
    needs_review: [],
    unassigned: [
      {
        id: DOC_ID,
        state: 'needs_review',
        review_state: 'pending',
        version: 1,
        source_kind: 'web',
        mime: 'application/pdf',
        created_at: NOW,
        updated_at: NOW,
        last_error_code: null,
        display_name: 'Candidate Receipt',
        category: null,
        issue_date: null,
        expiry_date: null,
        tax_year: null,
        confirmations: { category: false, issue_date: false, expiry_date: false, tax_year: false },
        needs_review: true,
        reasons: ['low_category_confidence'],
        entry_name: null,
      },
    ],
    truncated: { included: true, needs_review: true, unassigned: false, scan: false },
  }

  mockFetch((url, init) => {
    expect(init?.cache).toBe('no-store')
    const parsed = new URL(url, 'http://127.0.0.1')
    expect(parsed.pathname).toBe('/documents/api/tax/2025')
    expect(parsed.searchParams.get('limit')).toBe('2')
    expect(parsed.searchParams.get('bucket')).toBe('unassigned')
    expect(parsed.searchParams.get('offset')).toBe('2')
    return Response.json(summary)
  })
  expect(await getTaxSummary(2025, { limit: 2, bucket: 'unassigned', offset: 2 })).toEqual(summary)

  await expect(getTaxSummary(MIN_TAX_YEAR - 1)).rejects.toMatchObject({ code: 'invalid_tax_year', status: 422 })
  await expect(getTaxSummary(MAX_TAX_YEAR + 1)).rejects.toMatchObject({ code: 'invalid_tax_year', status: 422 })

  expect(taxExportUrl(2025, false)).toBe('/documents/api/tax/2025/export')
  expect(taxExportUrl(2025, true)).toBe('/documents/api/tax/2025/export?acknowledge_review_gaps=true')
  expect(() => taxExportUrl(1969, false)).toThrow(RangeError)

  expect(parseTaxExportFrameError('{"code":"review_gaps_unacknowledged","detail":"Raw"}')).toEqual({
    code: 'review_gaps_unacknowledged',
    message: 'Review gaps must be acknowledged before exporting.',
  })
  expect(parseTaxExportFrameError('<html>502 Bad Gateway</html>')).toBeNull()

  const fixedNow = new Date('2026-06-15T12:00:00Z')
  expect(defaultTaxYear(fixedNow)).toBe(2025)
  expect(parseTaxYearParam(new URLSearchParams('view=tax'), fixedNow)).toEqual({
    year: 2025,
    raw: '2025',
    error: null,
    explicit: false,
  })
  expect(parseTaxYearParam(new URLSearchParams('view=tax&year=2024'), fixedNow)).toEqual({
    year: 2024,
    raw: '2024',
    error: null,
    explicit: true,
  })
  expect(parseTaxYearParam(new URLSearchParams('view=tax&year=1969'), fixedNow)).toMatchObject({
    year: null,
    raw: '1969',
    explicit: true,
  })
  expect(validateTaxYearInput('2101').year).toBeNull()
  expect(validateTaxYearInput('1970')).toEqual({ year: 1970, error: null })
})
