import {
  ALLOWED_UPLOAD_MIMES,
  DOCUMENT_CATEGORIES,
  DOCUMENT_STATES,
  MAX_TAX_YEAR,
  MIN_TAX_YEAR,
  REVIEW_STATES,
  type AllowedUploadMime,
  type CategoryScore,
  type ConfirmationFlags,
  type DocumentCorrectionPayload,
  type DocumentDetail,
  type DocumentListItem,
  type DocumentListPage,
  type DocumentMetadata,
  type DocumentSummary,
  type DocumentTextRange,
  type DocumentUrlFilters,
  type IntakeReceipt,
  type OCRPageSummary,
  type OCRSummary,
  type PurgeReceipt,
  type ReprocessReceipt,
  type SearchSnippet,
  type TaxBucketKey,
  type TaxDocumentItem,
  type TaxTruncatedFlags,
  type TaxYearCounts,
  type TaxYearSummary,
  type VaultHealth,
  errorMessageForCode,
  filtersToApiParams,
} from './documentsTypes'

const DOCUMENTS_BASE = '/documents'
const DOCUMENTS_API = `${DOCUMENTS_BASE}/api`

export class DocumentsApiError extends Error {
  readonly status: number
  readonly code: string
  readonly retryable: boolean

  constructor(status: number, code: string, message: string, retryable = false) {
    super(message)
    this.name = 'DocumentsApiError'
    this.status = status
    this.code = code
    this.retryable = retryable
  }
}

export function isNotReadyError(error: unknown): error is DocumentsApiError {
  return (
    error instanceof DocumentsApiError &&
    (error.code === 'setup_required' || error.code === 'key_unavailable' || error.code === 'vault_corrupted')
  )
}

export function isVersionConflictError(error: unknown): error is DocumentsApiError {
  return error instanceof DocumentsApiError && error.code === 'version_conflict'
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value)

const isNullableString = (value: unknown): value is string | null =>
  value === null || typeof value === 'string'

const isNullableNumber = (value: unknown): value is number | null =>
  value === null || (typeof value === 'number' && Number.isFinite(value))

const isPositiveInt = (value: unknown): value is number =>
  typeof value === 'number' && Number.isInteger(value) && value >= 1

const isNonNegInt = (value: unknown): value is number =>
  typeof value === 'number' && Number.isInteger(value) && value >= 0

const isStringArray = (value: unknown): value is string[] =>
  Array.isArray(value) && value.every((item) => typeof item === 'string')

const isCategory = (value: unknown): boolean =>
  typeof value === 'string' && (DOCUMENT_CATEGORIES as readonly string[]).includes(value)

const isState = (value: unknown): boolean =>
  typeof value === 'string' && (DOCUMENT_STATES as readonly string[]).includes(value)

const isReviewState = (value: unknown): boolean =>
  typeof value === 'string' && (REVIEW_STATES as readonly string[]).includes(value)

function isConfirmations(value: unknown): value is ConfirmationFlags {
  return (
    isRecord(value) &&
    typeof value.category === 'boolean' &&
    typeof value.issue_date === 'boolean' &&
    typeof value.expiry_date === 'boolean' &&
    typeof value.tax_year === 'boolean'
  )
}

function isCategoryScore(value: unknown): value is CategoryScore {
  return isRecord(value) && isCategory(value.category) && isNonNegInt(value.score)
}

function isOCRPageSummary(value: unknown): value is OCRPageSummary {
  return (
    isRecord(value) &&
    isPositiveInt(value.page_number) &&
    typeof value.source === 'string' &&
    isNullableNumber(value.confidence) &&
    isNonNegInt(value.char_count) &&
    typeof value.elapsed_ms === 'number' &&
    Number.isFinite(value.elapsed_ms)
  )
}

function isOCRSummary(value: unknown): value is OCRSummary {
  return (
    isRecord(value) &&
    typeof value.backend === 'string' &&
    typeof value.mime === 'string' &&
    isNonNegInt(value.page_count) &&
    typeof value.truncated === 'boolean' &&
    typeof value.elapsed_ms === 'number' &&
    Number.isFinite(value.elapsed_ms) &&
    typeof value.peak_rss_mb === 'number' &&
    Number.isFinite(value.peak_rss_mb) &&
    Array.isArray(value.pages) &&
    value.pages.every(isOCRPageSummary)
  )
}

function isSearchSnippet(value: unknown): value is SearchSnippet {
  return (
    isRecord(value) &&
    typeof value.text === 'string' &&
    (value.source === 'text' || value.source === 'metadata') &&
    typeof value.phrase_match === 'boolean' &&
    isStringArray(value.matched_terms) &&
    typeof value.truncated_start === 'boolean' &&
    typeof value.truncated_end === 'boolean'
  )
}

function isDocumentMetadata(value: unknown): value is DocumentMetadata {
  return (
    isRecord(value) &&
    isNullableString(value.display_name) &&
    (value.category === null || isCategory(value.category)) &&
    isStringArray(value.tags) &&
    isNullableString(value.issue_date) &&
    isNullableString(value.expiry_date) &&
    (value.tax_year === null || isNonNegInt(value.tax_year)) &&
    isConfirmations(value.confirmations) &&
    typeof value.reminders_enabled === 'boolean' &&
    isNullableNumber(value.confidence) &&
    isNullableNumber(value.category_confidence) &&
    isNullableNumber(value.ocr_confidence) &&
    typeof value.needs_review === 'boolean' &&
    isStringArray(value.reasons) &&
    Array.isArray(value.candidates) &&
    value.candidates.every(isCategoryScore) &&
    isNullableString(value.rules_version) &&
    (value.ocr === null || isOCRSummary(value.ocr))
  )
}

export function isVaultHealth(value: unknown): value is VaultHealth {
  return (
    isRecord(value) &&
    value.status === 'ok' &&
    (value.readiness === 'ready' || value.readiness === 'setup_required' || value.readiness === 'key_unavailable')
  )
}

export function isDocumentSummary(value: unknown): value is DocumentSummary {
  return (
    isRecord(value) &&
    typeof value.id === 'string' &&
    value.id.length > 0 &&
    isState(value.state) &&
    isReviewState(value.review_state) &&
    isPositiveInt(value.version) &&
    typeof value.source_kind === 'string' &&
    typeof value.mime === 'string' &&
    isNonNegInt(value.ciphertext_size) &&
    typeof value.created_at === 'string' &&
    typeof value.updated_at === 'string' &&
    isNullableString(value.deleted_at) &&
    isNullableString(value.last_error_code)
  )
}

export function isDocumentListItem(value: unknown): value is DocumentListItem {
  return (
    isDocumentSummary(value) &&
    typeof (value as Record<string, unknown>).has_text === 'boolean' &&
    isNullableString((value as Record<string, unknown>).display_name) &&
    ((value as Record<string, unknown>).category === null || isCategory((value as Record<string, unknown>).category)) &&
    isStringArray((value as Record<string, unknown>).tags) &&
    isNullableString((value as Record<string, unknown>).issue_date) &&
    isNullableString((value as Record<string, unknown>).expiry_date) &&
    ((value as Record<string, unknown>).tax_year === null || isNonNegInt((value as Record<string, unknown>).tax_year)) &&
    isConfirmations((value as Record<string, unknown>).confirmations) &&
    typeof (value as Record<string, unknown>).reminders_enabled === 'boolean' &&
    typeof (value as Record<string, unknown>).needs_review === 'boolean' &&
    isNullableNumber((value as Record<string, unknown>).confidence) &&
    ((value as Record<string, unknown>).page_count === null || isNonNegInt((value as Record<string, unknown>).page_count)) &&
    ((value as Record<string, unknown>).snippet === null || isSearchSnippet((value as Record<string, unknown>).snippet))
  )
}

export function isDocumentListPage(value: unknown): value is DocumentListPage {
  return (
    isRecord(value) &&
    Array.isArray(value.items) &&
    value.items.every(isDocumentListItem) &&
    isPositiveInt(value.limit) &&
    typeof value.has_more === 'boolean' &&
    isNullableString(value.next_cursor) &&
    typeof value.candidates_truncated === 'boolean'
  )
}

export function isDocumentDetail(value: unknown): value is DocumentDetail {
  return (
    isDocumentSummary(value) &&
    typeof (value as Record<string, unknown>).has_text === 'boolean' &&
    isNullableString((value as Record<string, unknown>).job_state) &&
    ((value as Record<string, unknown>).job_attempts === null || isNonNegInt((value as Record<string, unknown>).job_attempts)) &&
    isDocumentMetadata((value as Record<string, unknown>).metadata)
  )
}

export function isDocumentTextRange(value: unknown): value is DocumentTextRange {
  return (
    isRecord(value) &&
    typeof value.document_id === 'string' &&
    isPositiveInt(value.version) &&
    (value.page === null || isPositiveInt(value.page)) &&
    isNonNegInt(value.page_count) &&
    isNonNegInt(value.offset) &&
    isPositiveInt(value.limit) &&
    isNonNegInt(value.total_chars) &&
    isNonNegInt(value.returned_chars) &&
    typeof value.has_more === 'boolean' &&
    (value.next_offset === null || isNonNegInt(value.next_offset)) &&
    typeof value.truncated === 'boolean' &&
    isNullableString(value.text)
  )
}

export function isIntakeReceipt(value: unknown): value is IntakeReceipt {
  return isRecord(value) && typeof value.id === 'string' && value.id.length > 0 && value.status === 'processing'
}

export function isReprocessReceipt(value: unknown): value is ReprocessReceipt {
  return (
    isRecord(value) &&
    typeof value.id === 'string' &&
    isState(value.state) &&
    isReviewState(value.review_state) &&
    isPositiveInt(value.version) &&
    typeof value.updated_at === 'string' &&
    isNullableString(value.job_state) &&
    (value.job_attempts === null || isNonNegInt(value.job_attempts))
  )
}

export function isPurgeReceipt(value: unknown): value is PurgeReceipt {
  return (
    isRecord(value) &&
    typeof value.document_id === 'string' &&
    isPositiveInt(value.purged_version) &&
    typeof value.purged_at === 'string' &&
    typeof value.backup_notice === 'string'
  )
}

function isTaxYearCounts(value: unknown): value is TaxYearCounts {
  return (
    isRecord(value) &&
    isNonNegInt(value.included) &&
    isNonNegInt(value.needs_review) &&
    isNonNegInt(value.unassigned)
  )
}

function isTaxTruncatedFlags(value: unknown): value is TaxTruncatedFlags {
  return (
    isRecord(value) &&
    typeof value.included === 'boolean' &&
    typeof value.needs_review === 'boolean' &&
    typeof value.unassigned === 'boolean' &&
    typeof value.scan === 'boolean'
  )
}

function hasTaxItemIdentity(value: Record<string, unknown>): boolean {
  return (
    typeof value.id === 'string' &&
    value.id.length > 0 &&
    isState(value.state) &&
    isReviewState(value.review_state) &&
    isPositiveInt(value.version)
  )
}

function hasTaxItemOrigin(value: Record<string, unknown>): boolean {
  return (
    typeof value.source_kind === 'string' &&
    typeof value.mime === 'string' &&
    typeof value.created_at === 'string' &&
    typeof value.updated_at === 'string' &&
    isNullableString(value.last_error_code)
  )
}

function hasTaxItemDates(value: Record<string, unknown>): boolean {
  return (
    isNullableString(value.display_name) &&
    (value.category === null || isCategory(value.category)) &&
    isNullableString(value.issue_date) &&
    isNullableString(value.expiry_date) &&
    (value.tax_year === null || isNonNegInt(value.tax_year))
  )
}

function hasTaxItemReview(value: Record<string, unknown>): boolean {
  return (
    isConfirmations(value.confirmations) &&
    typeof value.needs_review === 'boolean' &&
    isStringArray(value.reasons) &&
    isNullableString(value.entry_name)
  )
}

export function isTaxDocumentItem(value: unknown): value is TaxDocumentItem {
  return (
    isRecord(value) &&
    hasTaxItemIdentity(value) &&
    hasTaxItemOrigin(value) &&
    hasTaxItemDates(value) &&
    hasTaxItemReview(value)
  )
}

function isTaxDocumentList(value: unknown): value is TaxDocumentItem[] {
  return Array.isArray(value) && value.every(isTaxDocumentItem)
}

function hasTaxSummaryHeader(value: Record<string, unknown>): boolean {
  return (
    isNonNegInt(value.tax_year) &&
    value.tax_year >= MIN_TAX_YEAR &&
    value.tax_year <= MAX_TAX_YEAR &&
    typeof value.scope_notice === 'string' &&
    isTaxYearCounts(value.counts)
  )
}

function hasTaxSummaryFlags(value: Record<string, unknown>): boolean {
  return (
    typeof value.has_review_gaps === 'boolean' &&
    typeof value.export_requires_acknowledgement === 'boolean' &&
    isPositiveInt(value.limit) &&
    isTaxTruncatedFlags(value.truncated)
  )
}

export function isTaxYearSummary(value: unknown): value is TaxYearSummary {
  return (
    isRecord(value) &&
    hasTaxSummaryHeader(value) &&
    hasTaxSummaryFlags(value) &&
    isTaxDocumentList(value.included) &&
    isTaxDocumentList(value.needs_review) &&
    isTaxDocumentList(value.unassigned)
  )
}

async function parseErrorResponse(response: Response, fallback: string): Promise<DocumentsApiError> {
  let code = `http_${response.status}`
  let detail = fallback
  try {
    const body: unknown = await response.json()
    if (isRecord(body)) {
      if (typeof body.code === 'string' && body.code) code = body.code
      if (typeof body.detail === 'string' && body.detail) detail = body.detail
    }
  } catch {
    // Response may not be JSON (e.g. gateway 502/503).
  }
  const message = errorMessageForCode(code, detail)
  const retryable = response.status >= 500 || response.status === 408 || code === 'database_busy'
  return new DocumentsApiError(response.status, code, message, retryable)
}

async function requestJson<T>(
  url: string,
  init: RequestInit,
  valid: (value: unknown) => value is T,
  fallbackError: string,
): Promise<T> {
  let response: Response
  try {
    response = await fetch(url, { ...init, cache: 'no-store' })
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') throw error
    throw new DocumentsApiError(0, 'network_error', 'Cannot reach the documents service. Check the connection and retry.', true)
  }
  if (!response.ok) {
    throw await parseErrorResponse(response, fallbackError)
  }
  let body: unknown
  try {
    body = await response.json()
  } catch {
    throw new DocumentsApiError(response.status, 'invalid_response', 'Documents service returned an unexpected response.', true)
  }
  if (!valid(body)) {
    throw new DocumentsApiError(response.status, 'invalid_response', 'Documents service returned an unexpected response.', true)
  }
  return body
}

function etagFor(version: number): string {
  return `"v${version}"`
}

export function documentRawUrl(id: string): string {
  return `${DOCUMENTS_API}/documents/${encodeURIComponent(id)}/raw`
}

export function taxExportUrl(year: number, acknowledgeReviewGaps: boolean): string {
  if (!Number.isInteger(year) || year < MIN_TAX_YEAR || year > MAX_TAX_YEAR) {
    throw new RangeError(`Tax year must be between ${MIN_TAX_YEAR} and ${MAX_TAX_YEAR}.`)
  }
  const base = `${DOCUMENTS_API}/tax/${year}/export`
  return acknowledgeReviewGaps ? `${base}?acknowledge_review_gaps=true` : base
}

export function parseTaxExportFrameError(bodyText: string): { code: string; message: string } | null {
  const trimmed = bodyText.trim()
  if (!trimmed) return null
  try {
    const body: unknown = JSON.parse(trimmed)
    if (isRecord(body) && typeof body.code === 'string' && body.code) {
      const detail = typeof body.detail === 'string' && body.detail ? body.detail : 'Could not export tax ZIP.'
      return { code: body.code, message: errorMessageForCode(body.code, detail) }
    }
  } catch {
    // Non-JSON response body (for example a gateway 502/503 HTML page).
  }
  return null
}

export function getTaxSummary(
  year: number,
  options: { limit?: number; bucket?: TaxBucketKey; offset?: number; signal?: AbortSignal } = {},
): Promise<TaxYearSummary> {
  if (!Number.isInteger(year) || year < MIN_TAX_YEAR || year > MAX_TAX_YEAR) {
    return Promise.reject(
      new DocumentsApiError(
        422,
        'invalid_tax_year',
        `Tax year must be a 4-digit year between ${MIN_TAX_YEAR} and ${MAX_TAX_YEAR}.`,
        false,
      ),
    )
  }
  const params = new URLSearchParams()
  if (options.limit != null) params.set('limit', String(options.limit))
  if (options.bucket != null) {
    params.set('bucket', options.bucket)
    if (options.offset != null) params.set('offset', String(options.offset))
  }
  const qs = params.toString()
  return requestJson(
    `${DOCUMENTS_API}/tax/${year}${qs ? `?${qs}` : ''}`,
    { method: 'GET', signal: options.signal },
    isTaxYearSummary,
    'Could not load annual tax summary.',
  )
}

export function fetchVaultHealth(signal?: AbortSignal): Promise<VaultHealth> {
  return requestJson(
    `${DOCUMENTS_BASE}/healthz`,
    { method: 'GET', signal },
    isVaultHealth,
    'Could not check vault readiness.',
  )
}

export function listDocuments(
  filters: DocumentUrlFilters,
  options: { cursor?: string | null; limit?: number; signal?: AbortSignal } = {},
): Promise<DocumentListPage> {
  const params = filtersToApiParams(filters, options)
  return requestJson(
    `${DOCUMENTS_API}/documents?${params}`,
    { method: 'GET', signal: options.signal },
    isDocumentListPage,
    'Could not load documents.',
  )
}

export function getDocument(id: string, signal?: AbortSignal): Promise<DocumentDetail> {
  return requestJson(
    `${DOCUMENTS_API}/documents/${encodeURIComponent(id)}`,
    { method: 'GET', signal },
    isDocumentDetail,
    'Could not load document details.',
  )
}

export function getDocumentText(
  id: string,
  options: { page?: number | null; offset?: number; limit?: number; signal?: AbortSignal } = {},
): Promise<DocumentTextRange> {
  const params = new URLSearchParams()
  if (options.page != null) params.set('page', String(options.page))
  if (options.offset != null && options.offset > 0) params.set('offset', String(options.offset))
  if (options.limit != null) params.set('limit', String(options.limit))
  const qs = params.toString()
  return requestJson(
    `${DOCUMENTS_API}/documents/${encodeURIComponent(id)}/text${qs ? `?${qs}` : ''}`,
    { method: 'GET', signal: options.signal },
    isDocumentTextRange,
    'Could not load extracted text.',
  )
}

export async function fetchDocumentRawBlob(
  id: string,
  signal?: AbortSignal,
): Promise<{ blob: Blob; mime: string }> {
  let response: Response
  try {
    response = await fetch(documentRawUrl(id), { method: 'GET', signal, cache: 'no-store' })
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') throw error
    throw new DocumentsApiError(0, 'network_error', 'Cannot reach the documents service to load the original.', true)
  }
  if (!response.ok) {
    throw await parseErrorResponse(response, 'Could not decrypt the original document.')
  }
  const contentType = response.headers.get('content-type')?.split(';')[0]?.trim().toLowerCase() ?? ''
  if (!(ALLOWED_UPLOAD_MIMES as readonly string[]).includes(contentType)) {
    throw new DocumentsApiError(response.status, 'unsupported_mime', 'Server returned an unsupported media type.', false)
  }
  const blob = await response.blob()
  return { blob, mime: contentType }
}

export function uploadDocument(
  file: Blob,
  options: { mime: AllowedUploadMime; externalId?: string; signal?: AbortSignal },
): Promise<IntakeReceipt> {
  const params = new URLSearchParams({ source: 'web' })
  if (options.externalId) params.set('external_id', options.externalId)
  return requestJson(
    `${DOCUMENTS_API}/documents?${params}`,
    {
      method: 'POST',
      signal: options.signal,
      headers: { 'Content-Type': options.mime },
      body: file,
    },
    isIntakeReceipt,
    'Could not upload document.',
  )
}

export function patchDocument(
  id: string,
  expectedVersion: number,
  patch: DocumentCorrectionPayload,
  signal?: AbortSignal,
): Promise<DocumentDetail> {
  return requestJson(
    `${DOCUMENTS_API}/documents/${encodeURIComponent(id)}`,
    {
      method: 'PATCH',
      signal,
      headers: {
        'Content-Type': 'application/json',
        'If-Match': etagFor(expectedVersion),
      },
      body: JSON.stringify({ expected_version: expectedVersion, ...patch }),
    },
    isDocumentDetail,
    'Could not save document changes.',
  )
}

export function reprocessDocument(
  id: string,
  expectedVersion: number,
  signal?: AbortSignal,
): Promise<ReprocessReceipt> {
  return requestJson(
    `${DOCUMENTS_API}/documents/${encodeURIComponent(id)}/reprocess`,
    {
      method: 'POST',
      signal,
      headers: {
        'Content-Type': 'application/json',
        'If-Match': etagFor(expectedVersion),
      },
      body: JSON.stringify({ expected_version: expectedVersion }),
    },
    isReprocessReceipt,
    'Could not queue document reprocessing.',
  )
}

export function trashDocument(
  id: string,
  expectedVersion: number,
  signal?: AbortSignal,
): Promise<DocumentSummary> {
  const params = new URLSearchParams({ expected_version: String(expectedVersion) })
  return requestJson(
    `${DOCUMENTS_API}/documents/${encodeURIComponent(id)}?${params}`,
    {
      method: 'DELETE',
      signal,
      headers: { 'If-Match': etagFor(expectedVersion) },
    },
    isDocumentSummary,
    'Could not move document to trash.',
  )
}

export function restoreDocument(
  id: string,
  expectedVersion: number,
  signal?: AbortSignal,
): Promise<DocumentSummary> {
  return requestJson(
    `${DOCUMENTS_API}/trash/${encodeURIComponent(id)}/restore`,
    {
      method: 'POST',
      signal,
      headers: {
        'Content-Type': 'application/json',
        'If-Match': etagFor(expectedVersion),
      },
      body: JSON.stringify({ expected_version: expectedVersion }),
    },
    isDocumentSummary,
    'Could not restore document from trash.',
  )
}

export function purgeDocument(
  id: string,
  expectedVersion: number,
  confirmation: string,
  signal?: AbortSignal,
): Promise<PurgeReceipt> {
  return requestJson(
    `${DOCUMENTS_API}/trash/${encodeURIComponent(id)}`,
    {
      method: 'DELETE',
      signal,
      headers: {
        'Content-Type': 'application/json',
        'If-Match': etagFor(expectedVersion),
      },
      body: JSON.stringify({ expected_version: expectedVersion, confirmation }),
    },
    isPurgeReceipt,
    'Could not permanently delete document.',
  )
}
