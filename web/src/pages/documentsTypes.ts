import type { ParamChanges } from '../urlParams'

export const DOCUMENT_CATEGORIES = [
  'identity',
  'passport',
  'driver_licence',
  'lease',
  'warranty',
  'tax_receipt',
  'insurance',
  'other',
] as const

export type DocumentCategory = (typeof DOCUMENT_CATEGORIES)[number]

export const EXPIRY_CATEGORIES: ReadonlySet<DocumentCategory> = new Set([
  'identity',
  'passport',
  'driver_licence',
  'lease',
  'warranty',
  'insurance',
])

export const DOCUMENT_STATES = ['processing', 'ready', 'needs_review', 'failed'] as const
export type DocumentState = (typeof DOCUMENT_STATES)[number]

export const REVIEW_STATES = ['none', 'pending', 'reviewed'] as const
export type ReviewState = (typeof REVIEW_STATES)[number]

export const EXPIRY_WINDOWS = [
  'expired',
  'within_7d',
  'within_30d',
  'within_90d',
  'within_180d',
  'has_expiry',
] as const
export type ExpiryWindow = (typeof EXPIRY_WINDOWS)[number]

export const REVIEW_FILTERS = ['needs_review', 'reviewed', 'processing', 'failed'] as const
export type ReviewFilter = (typeof REVIEW_FILTERS)[number]

export const ALLOWED_UPLOAD_MIMES = [
  'application/pdf',
  'image/jpeg',
  'image/png',
  'image/webp',
  'image/heic',
  'image/heif',
] as const
export type AllowedUploadMime = (typeof ALLOWED_UPLOAD_MIMES)[number]

export const UPLOAD_ACCEPT =
  '.pdf,.jpg,.jpeg,.png,.webp,.heic,.heif,application/pdf,image/jpeg,image/png,image/webp,image/heic,image/heif'

export const MAX_UPLOAD_BYTES = 25 * 1024 * 1024 // 25 MiB
export const MAX_UPLOAD_SELECTION = 10
export const MAX_DISPLAY_NAME_CHARS = 200
export const MAX_TAGS = 20
export const MAX_TAG_CHARS = 64
export const MIN_DATE_YEAR = 1900
export const MAX_DATE_YEAR = 2150
export const MIN_TAX_YEAR = 1970
export const MAX_TAX_YEAR = 2100
export const DEFAULT_LIST_LIMIT = 50
export const DEFAULT_TEXT_LIMIT = 20_000
export const DEFAULT_TAX_SUMMARY_LIMIT = 200
export const MAX_TAX_EXPORT_DOCUMENTS = 1_000
export const TRASH_RETENTION_DAYS = 30

export const TAX_FALLBACK_SCOPE_NOTICE =
  'Lists documents assigned to this year in the local vault. Review gaps and missing records must be verified by the operator.'

export type VaultReadiness = 'ready' | 'setup_required' | 'key_unavailable'

export type VaultHealth = {
  status: 'ok'
  readiness: VaultReadiness
}

export type ConfirmationFlags = {
  category: boolean
  issue_date: boolean
  expiry_date: boolean
  tax_year: boolean
}

export type ConfirmableField = keyof ConfirmationFlags

export type CategoryScore = {
  category: DocumentCategory
  score: number
}

export type OCRPageSummary = {
  page_number: number
  source: string
  confidence: number | null
  char_count: number
  elapsed_ms: number
}

export type OCRSummary = {
  backend: string
  mime: string
  page_count: number
  truncated: boolean
  elapsed_ms: number
  peak_rss_mb: number
  pages: OCRPageSummary[]
}

export type DocumentMetadata = {
  display_name: string | null
  category: DocumentCategory | null
  tags: string[]
  issue_date: string | null
  expiry_date: string | null
  tax_year: number | null
  confirmations: ConfirmationFlags
  reminders_enabled: boolean
  confidence: number | null
  category_confidence: number | null
  ocr_confidence: number | null
  needs_review: boolean
  reasons: string[]
  candidates: CategoryScore[]
  rules_version: string | null
  ocr: OCRSummary | null
}

export type SearchSnippet = {
  text: string
  source: 'text' | 'metadata'
  phrase_match: boolean
  matched_terms: string[]
  truncated_start: boolean
  truncated_end: boolean
}

export type DocumentListItem = {
  id: string
  state: DocumentState
  review_state: ReviewState
  version: number
  source_kind: string
  mime: string
  ciphertext_size: number
  created_at: string
  updated_at: string
  deleted_at: string | null
  last_error_code: string | null
  has_text: boolean
  display_name: string | null
  category: DocumentCategory | null
  tags: string[]
  issue_date: string | null
  expiry_date: string | null
  tax_year: number | null
  confirmations: ConfirmationFlags
  reminders_enabled: boolean
  needs_review: boolean
  confidence: number | null
  page_count: number | null
  snippet: SearchSnippet | null
}

export type DocumentListPage = {
  items: DocumentListItem[]
  limit: number
  has_more: boolean
  next_cursor: string | null
  candidates_truncated: boolean
}

export type DocumentDetail = {
  id: string
  state: DocumentState
  review_state: ReviewState
  version: number
  source_kind: string
  mime: string
  ciphertext_size: number
  created_at: string
  updated_at: string
  deleted_at: string | null
  last_error_code: string | null
  has_text: boolean
  job_state: string | null
  job_attempts: number | null
  metadata: DocumentMetadata
}

export type DocumentTextRange = {
  document_id: string
  version: number
  page: number | null
  page_count: number
  offset: number
  limit: number
  total_chars: number
  returned_chars: number
  has_more: boolean
  next_offset: number | null
  truncated: boolean
  text: string | null
}

export type DocumentSummary = {
  id: string
  state: DocumentState
  review_state: ReviewState
  version: number
  source_kind: string
  mime: string
  ciphertext_size: number
  created_at: string
  updated_at: string
  deleted_at: string | null
  last_error_code: string | null
}

export type IntakeReceipt = {
  id: string
  status: 'processing'
}

export type ReprocessReceipt = {
  id: string
  state: DocumentState
  review_state: ReviewState
  version: number
  updated_at: string
  job_state: string | null
  job_attempts: number | null
}

export type PurgeReceipt = {
  document_id: string
  purged_version: number
  purged_at: string
  backup_notice: string
}

export type DocumentCorrectionPayload = {
  display_name?: string | null
  category?: DocumentCategory
  tags?: string[]
  issue_date?: string | null
  expiry_date?: string | null
  tax_year?: number | null
  confirmations?: Partial<ConfirmationFlags>
  reminders_enabled?: boolean
}

export type DocumentEditDraft = {
  displayName: string
  category: DocumentCategory | ''
  tagsInput: string
  issueDate: string
  expiryDate: string
  taxYear: string
  remindersEnabled: boolean
  confirmations: ConfirmationFlags
}

export type DocumentUrlFilters = {
  q: string
  category: DocumentCategory | ''
  review: ReviewFilter | ''
  expiry: ExpiryWindow | ''
  taxYear: string
  trash: boolean
}

export type DocumentView = 'vault' | 'tax' | 'trash'
export type TaxBucketKey = 'included' | 'needs_review' | 'unassigned'

export type TaxYearCounts = {
  included: number
  needs_review: number
  unassigned: number
}

export type TaxTruncatedFlags = {
  included: boolean
  needs_review: boolean
  unassigned: boolean
  scan: boolean
}

export type TaxDocumentItem = {
  id: string
  state: DocumentState
  review_state: ReviewState
  version: number
  source_kind: string
  mime: string
  created_at: string
  updated_at: string
  last_error_code: string | null
  display_name: string | null
  category: DocumentCategory | null
  issue_date: string | null
  expiry_date: string | null
  tax_year: number | null
  confirmations: ConfirmationFlags
  needs_review: boolean
  reasons: string[]
  entry_name: string | null
}

export type TaxYearSummary = {
  tax_year: number
  scope_notice: string
  counts: TaxYearCounts
  has_review_gaps: boolean
  export_requires_acknowledgement: boolean
  limit: number
  included: TaxDocumentItem[]
  needs_review: TaxDocumentItem[]
  unassigned: TaxDocumentItem[]
  truncated: TaxTruncatedFlags
}

export type UploadItemStatus = 'queued' | 'uploading' | 'processing' | 'failed' | 'rejected'

export type UploadBatchItem = {
  clientId: string
  label: string
  sizeBytes: number
  mime: AllowedUploadMime | null
  externalId: string
  file: File
  status: UploadItemStatus
  documentId: string | null
  errorCode: string | null
  message: string | null
}

const CATEGORY_LABELS: Record<DocumentCategory, string> = {
  identity: 'Identity',
  passport: 'Passport',
  driver_licence: 'Driver licence',
  lease: 'Lease',
  warranty: 'Warranty',
  tax_receipt: 'Tax receipt',
  insurance: 'Insurance',
  other: 'Other',
}

const STATE_LABELS: Record<DocumentState, string> = {
  processing: 'processing',
  ready: 'ready',
  needs_review: 'needs review',
  failed: 'OCR failed',
}

const EXPIRY_LABELS: Record<ExpiryWindow, string> = {
  expired: 'Expired',
  within_7d: 'Within 7 days',
  within_30d: 'Within 30 days',
  within_90d: 'Within 90 days',
  within_180d: 'Within 180 days',
  has_expiry: 'Has expiry date',
}

const REVIEW_FILTER_LABELS: Record<ReviewFilter, string> = {
  needs_review: 'Needs review',
  reviewed: 'Reviewed',
  processing: 'Processing',
  failed: 'OCR failed',
}

const REASON_LABELS: Record<string, string> = {
  category_anchor_match: 'Matched category anchors',
  expiry_label_match: 'Matched expiry label',
  issue_label_match: 'Matched issue date label',
  tax_year_label_match: 'Matched tax year label',
  empty_text: 'No OCR text was extracted',
  no_category_match: 'No category matched automatically',
  low_category_confidence: 'Category confidence is below auto-confirm threshold',
  conflicting_categories: 'Multiple categories scored closely',
  missing_ocr_confidence: 'OCR confidence was unavailable',
  low_ocr_confidence: 'OCR confidence is low',
  ambiguous_date: 'Extracted date format is ambiguous',
  impossible_date: 'Extracted date is invalid',
  conflicting_dates: 'Multiple conflicting dates found',
  expiry_before_issue: 'Extracted expiry date precedes issue date',
  conflicting_tax_years: 'Multiple conflicting tax years found',
  ocr_digit_drift: 'Possible OCR digit drift (0/O) in date',
  input_truncated: 'Document text exceeded extraction bounds',
  malformed_text: 'Extracted text contained malformed characters',
  category_expiry_mismatch: 'Expiry date does not apply to this category',
  category_tax_year_mismatch: 'Tax year only applies to tax receipts',
}

const ERROR_MESSAGES: Record<string, string> = {
  setup_required: 'Vault setup is required on the host before files can be read or uploaded.',
  key_unavailable: 'Vault key is unavailable on the host Keychain.',
  vault_corrupted: 'Vault integrity check failed for this encrypted record.',
  document_not_found: 'This document no longer exists.',
  version_conflict: 'This document changed since it was loaded. Review the latest version and save again.',
  document_trashed: 'Restore this document from trash before editing or reprocessing it.',
  document_not_trashed: 'This document is not in trash.',
  document_already_trashed: 'This document is already in trash.',
  document_processing: 'This document is already processing locally.',
  unsupported_mime: 'Unsupported file type. Use PDF, JPEG, PNG, WebP, or HEIC.',
  mime_mismatch: 'File contents do not match the declared file type.',
  empty_document: 'Empty files cannot be uploaded.',
  file_too_large: 'File exceeds the 25 MiB limit.',
  database_busy: 'The vault database is busy. Retry shortly.',
  expiry_before_issue: 'Expiry date cannot be earlier than issue date.',
  category_expiry_mismatch: 'Expiry date is not allowed for this category.',
  category_tax_year_mismatch: 'Tax year is only allowed for tax receipts.',
  invalid_display_name: 'Display name must be 1–200 characters with no control characters.',
  invalid_category: 'Select a valid document category.',
  invalid_tags: 'Tags must be up to 20 non-empty items of at most 64 characters each.',
  invalid_date: 'Use a valid YYYY-MM-DD date.',
  invalid_tax_year: 'Tax year must be a 4-digit year between 1970 and 2100.',
  review_gaps_unacknowledged: 'Review gaps must be acknowledged before exporting.',
  tax_export_limit_exceeded: 'This export exceeds archive safety limits (1,000 documents, 2 GiB, or 5,000 scanned rows).',
  invalid_confirmations: 'Invalid field confirmation change.',
  invalid_purge_confirmation: 'Type the exact confirmation phrase to permanently delete this document.',
  empty_correction: 'Make a change or confirm a field before saving.',
  password_protected_pdf: 'PDF is password-protected and could not be read locally.',
  corrupt_pdf: 'PDF could not be decoded locally.',
  corrupt_image: 'Image could not be decoded locally.',
  page_limit_exceeded: 'PDF exceeded the 100-page local OCR limit.',
  image_dimensions_exceeded: 'Image dimensions exceeded the local OCR limit.',
  render_failed: 'PDF page rendering failed during local OCR.',
  vision_failed: 'Local OCR failed to recognize text.',
  ocr_timeout: 'Local OCR timed out after 300 seconds.',
  ocr_worker_failed: 'Local OCR worker exited unexpectedly.',
  processing_failed: 'Local processing failed.',
  worker_interrupted: 'Local processing was interrupted and retried.',
}

export const categoryLabel = (category: DocumentCategory | null): string =>
  category ? CATEGORY_LABELS[category] : 'Uncategorized'

export const stateLabel = (state: DocumentState): string => STATE_LABELS[state]

export const expiryWindowLabel = (window: ExpiryWindow): string => EXPIRY_LABELS[window]

export const reviewFilterLabel = (filter: ReviewFilter): string => REVIEW_FILTER_LABELS[filter]

export const reasonLabel = (code: string): string => REASON_LABELS[code] ?? code.replace(/_/g, ' ')

export const errorMessageForCode = (code: string | null | undefined, fallback: string): string =>
  (code && ERROR_MESSAGES[code]) || fallback

export function stateTone(state: DocumentState): 'neutral' | 'good' | 'warn' | 'bad' {
  switch (state) {
    case 'ready': return 'good'
    case 'needs_review': return 'warn'
    case 'failed': return 'bad'
    case 'processing': return 'neutral'
  }
}

export function shortDocId(id: string): string {
  return id.startsWith('doc_') ? id.slice(4, 12) : id.slice(0, 8)
}

export function documentTitle(doc: {
  id: string
  display_name?: string | null
  category?: DocumentCategory | null
  metadata?: { display_name: string | null; category: DocumentCategory | null }
}): string {
  const name = doc.metadata ? doc.metadata.display_name : doc.display_name
  if (name && name.trim()) return name.trim()
  const category = doc.metadata ? doc.metadata.category : doc.category
  if (category) return `${categoryLabel(category)} · ${shortDocId(doc.id)}`
  return `Document · ${shortDocId(doc.id)}`
}

export function mimeLabel(mime: string): string {
  switch (mime) {
    case 'application/pdf': return 'PDF'
    case 'image/jpeg': return 'JPEG'
    case 'image/png': return 'PNG'
    case 'image/webp': return 'WebP'
    case 'image/heic': return 'HEIC'
    case 'image/heif': return 'HEIF'
    default: return mime
  }
}

export function purgeConfirmationToken(id: string): string {
  return `purge:${id}`
}

export function supportsExpiry(category: DocumentCategory | '' | null): boolean {
  return Boolean(category && EXPIRY_CATEGORIES.has(category))
}

export function supportsTaxYear(category: DocumentCategory | '' | null): boolean {
  return category === 'tax_receipt'
}

export function parseUrlFilters(params: URLSearchParams): DocumentUrlFilters {
  const rawCategory = params.get('category') ?? ''
  const category = (DOCUMENT_CATEGORIES as readonly string[]).includes(rawCategory)
    ? (rawCategory as DocumentCategory)
    : ''
  const rawReview = params.get('review') ?? ''
  const review = (REVIEW_FILTERS as readonly string[]).includes(rawReview)
    ? (rawReview as ReviewFilter)
    : ''
  const rawExpiry = params.get('expiry') ?? ''
  const expiry = (EXPIRY_WINDOWS as readonly string[]).includes(rawExpiry)
    ? (rawExpiry as ExpiryWindow)
    : ''
  const rawTaxYear = (params.get('tax_year') ?? '').trim()
  const taxYear = /^[0-9]{4}$/.test(rawTaxYear) ? rawTaxYear : ''
  const trash = params.get('trash') === 'true' || params.get('trash') === '1'
  return {
    q: params.get('q') ?? '',
    category,
    review,
    expiry,
    taxYear,
    trash,
  }
}

export function parseDocumentView(params: URLSearchParams): DocumentView {
  if (params.get('view') === 'tax') return 'tax'
  if (params.get('trash') === 'true' || params.get('trash') === '1') return 'trash'
  return 'vault'
}

export function defaultTaxYear(now: Date = new Date()): number {
  const prior = now.getFullYear() - 1
  return Math.min(MAX_TAX_YEAR, Math.max(MIN_TAX_YEAR, prior))
}

export function validateTaxYearInput(raw: string): { year: number | null; error: string | null } {
  const trimmed = raw.trim()
  if (!/^[0-9]{4}$/.test(trimmed)) {
    return { year: null, error: `Enter a 4-digit tax year between ${MIN_TAX_YEAR} and ${MAX_TAX_YEAR}.` }
  }
  const parsed = Number(trimmed)
  if (!Number.isInteger(parsed) || parsed < MIN_TAX_YEAR || parsed > MAX_TAX_YEAR) {
    return { year: null, error: `Tax year ${trimmed} is outside the supported range (${MIN_TAX_YEAR}–${MAX_TAX_YEAR}).` }
  }
  return { year: parsed, error: null }
}

export function parseTaxYearParam(
  params: URLSearchParams,
  now: Date = new Date(),
): { year: number | null; raw: string; error: string | null; explicit: boolean } {
  const raw = (params.get('year') ?? '').trim()
  if (!raw) {
    const fallback = defaultTaxYear(now)
    return { year: fallback, raw: String(fallback), error: null, explicit: false }
  }
  const validated = validateTaxYearInput(raw)
  return { year: validated.year, raw, error: validated.error, explicit: true }
}

export function taxDownloadFilename(year: number): string {
  return `tax-packet-${year}.zip`
}

export function countActiveFilters(filters: DocumentUrlFilters): number {
  let count = 0
  if (filters.category) count++
  if (filters.review) count++
  if (filters.expiry) count++
  if (filters.taxYear) count++
  return count
}

export function hasAnyQueryOrFilter(filters: DocumentUrlFilters): boolean {
  return Boolean(filters.q.trim() || countActiveFilters(filters) > 0)
}

export function filterParamChanges(patch: Partial<DocumentUrlFilters>): ParamChanges {
  const changes: ParamChanges = {}
  if ('q' in patch) changes.q = patch.q?.trim() || null
  if ('category' in patch) changes.category = patch.category || null
  if ('review' in patch) changes.review = patch.review || null
  if ('expiry' in patch) changes.expiry = patch.expiry || null
  if ('taxYear' in patch) changes.tax_year = patch.taxYear?.trim() || null
  if ('trash' in patch) changes.trash = patch.trash ? 'true' : null
  return changes
}

export function filtersToApiParams(
  filters: DocumentUrlFilters,
  options: { cursor?: string | null; limit?: number } = {},
): URLSearchParams {
  const params = new URLSearchParams()
  const q = filters.q.trim()
  if (q) params.set('q', q)
  if (filters.category) params.set('category', filters.category)
  if (filters.review === 'needs_review') params.set('needs_review', 'true')
  else if (filters.review === 'reviewed') params.set('review_state', 'reviewed')
  else if (filters.review === 'processing') params.set('state', 'processing')
  else if (filters.review === 'failed') params.set('state', 'failed')
  if (filters.expiry) params.set('expiry_window', filters.expiry)
  if (filters.taxYear && /^[0-9]{4}$/.test(filters.taxYear)) {
    const year = Number(filters.taxYear)
    if (year >= MIN_TAX_YEAR && year <= MAX_TAX_YEAR) params.set('tax_year', String(year))
  }
  if (filters.trash) params.set('trash', 'true')
  params.set('limit', String(options.limit ?? DEFAULT_LIST_LIMIT))
  if (options.cursor) params.set('cursor', options.cursor)
  return params
}

const EXTENSION_MIMES: Record<string, AllowedUploadMime> = {
  pdf: 'application/pdf',
  jpg: 'image/jpeg',
  jpeg: 'image/jpeg',
  png: 'image/png',
  webp: 'image/webp',
  heic: 'image/heic',
  heif: 'image/heif',
}

export function detectUploadMime(file: Pick<File, 'name' | 'type'>): AllowedUploadMime | null {
  const rawType = file.type.split(';')[0]?.trim().toLowerCase() ?? ''
  if ((ALLOWED_UPLOAD_MIMES as readonly string[]).includes(rawType)) {
    return rawType as AllowedUploadMime
  }
  const dot = file.name.lastIndexOf('.')
  if (dot > 0 && dot < file.name.length - 1) {
    const ext = file.name.slice(dot + 1).toLowerCase()
    if (ext in EXTENSION_MIMES) return EXTENSION_MIMES[ext]
  }
  return null
}

export function clientUploadHint(file: Pick<File, 'name' | 'type' | 'size'>): {
  mime: AllowedUploadMime | null
  rejection: { code: string; message: string } | null
} {
  if (file.size === 0) {
    return {
      mime: detectUploadMime(file),
      rejection: { code: 'empty_document', message: 'Empty file (0 B). Select a non-empty PDF or image.' },
    }
  }
  if (file.size > MAX_UPLOAD_BYTES) {
    return {
      mime: detectUploadMime(file),
      rejection: { code: 'file_too_large', message: 'Exceeds the 25 MiB per-file limit.' },
    }
  }
  const mime = detectUploadMime(file)
  if (!mime) {
    return {
      mime: null,
      rejection: { code: 'unsupported_mime', message: 'Unsupported type. Use PDF, JPEG, PNG, WebP, or HEIC.' },
    }
  }
  return { mime, rejection: null }
}

const ISO_DATE_RE = /^([0-9]{4})-([0-9]{2})-([0-9]{2})$/

export function isValidIsoDate(value: string): boolean {
  const match = ISO_DATE_RE.exec(value)
  if (!match) return false
  const year = Number(match[1])
  const month = Number(match[2])
  const day = Number(match[3])
  if (year < MIN_DATE_YEAR || year > MAX_DATE_YEAR || month < 1 || month > 12 || day < 1 || day > 31) return false
  const parsed = new Date(Date.UTC(year, month - 1, day))
  return (
    parsed.getUTCFullYear() === year &&
    parsed.getUTCMonth() === month - 1 &&
    parsed.getUTCDate() === day
  )
}

export function hasControlCharacters(value: string): boolean {
  for (let i = 0; i < value.length; i++) {
    const code = value.charCodeAt(i)
    if (code < 32 || code === 127) return true
  }
  return false
}

export function parseTagsInput(raw: string): string[] {
  const deduped: string[] = []
  const seen = new Set<string>()
  for (const part of raw.split(',')) {
    const trimmed = part.trim()
    if (!trimmed) continue
    const key = trimmed.toLowerCase()
    if (!seen.has(key)) {
      seen.add(key)
      deduped.push(trimmed)
    }
  }
  return deduped
}

export function draftFromDetail(detail: DocumentDetail): DocumentEditDraft {
  const { metadata } = detail
  return {
    displayName: metadata.display_name ?? '',
    category: metadata.category ?? '',
    tagsInput: metadata.tags.join(', '),
    issueDate: metadata.issue_date ?? '',
    expiryDate: metadata.expiry_date ?? '',
    taxYear: metadata.tax_year !== null ? String(metadata.tax_year) : '',
    remindersEnabled: metadata.reminders_enabled,
    confirmations: { ...metadata.confirmations },
  }
}

function sameStringList(a: readonly string[], b: readonly string[]): boolean {
  return a.length === b.length && a.every((item, index) => item === b[index])
}

export function draftsEqual(a: DocumentEditDraft, b: DocumentEditDraft): boolean {
  return (
    a.displayName === b.displayName &&
    a.category === b.category &&
    a.tagsInput === b.tagsInput &&
    a.issueDate === b.issueDate &&
    a.expiryDate === b.expiryDate &&
    a.taxYear === b.taxYear &&
    a.remindersEnabled === b.remindersEnabled &&
    a.confirmations.category === b.confirmations.category &&
    a.confirmations.issue_date === b.confirmations.issue_date &&
    a.confirmations.expiry_date === b.confirmations.expiry_date &&
    a.confirmations.tax_year === b.confirmations.tax_year
  )
}

export function isDraftDirty(detail: DocumentDetail, draft: DocumentEditDraft): boolean {
  const built = buildCorrectionPatch(detail, draft)
  return built.error !== null || built.patch !== null
}

export function hasDraftEdits(detail: DocumentDetail, draft: DocumentEditDraft): boolean {
  return isDraftDirty(detail, draft) || !draftsEqual(draftFromDetail(detail), draft)
}

export function buildCorrectionPatch(
  detail: DocumentDetail,
  draft: DocumentEditDraft,
): { patch: DocumentCorrectionPayload | null; error: string | null } {
  const meta = detail.metadata
  const patch: DocumentCorrectionPayload = {}

  const nextName = draft.displayName.trim() || null
  if (nextName !== null) {
    if (hasControlCharacters(nextName) || nextName.length > MAX_DISPLAY_NAME_CHARS) {
      return { patch: null, error: `Display name must be at most ${MAX_DISPLAY_NAME_CHARS} characters with no control characters.` }
    }
  }
  if (nextName !== (meta.display_name ?? null)) {
    patch.display_name = nextName
  }

  const nextCategory = draft.category || null
  if (nextCategory && nextCategory !== meta.category) {
    patch.category = nextCategory
  }

  const nextTags = parseTagsInput(draft.tagsInput)
  if (nextTags.length > MAX_TAGS) {
    return { patch: null, error: `Use at most ${MAX_TAGS} tags.` }
  }
  for (const tag of nextTags) {
    if (hasControlCharacters(tag) || tag.length > MAX_TAG_CHARS) {
      return { patch: null, error: `Each tag must be at most ${MAX_TAG_CHARS} characters with no control characters.` }
    }
  }
  if (!sameStringList(nextTags, meta.tags)) {
    patch.tags = nextTags
  }

  const nextIssue = draft.issueDate.trim() || null
  if (nextIssue !== null && !isValidIsoDate(nextIssue)) {
    return { patch: null, error: 'Issue date must be a valid YYYY-MM-DD date.' }
  }
  if (nextIssue !== (meta.issue_date ?? null)) {
    patch.issue_date = nextIssue
  }

  const effectiveCategory = nextCategory ?? meta.category
  const nextExpiry = supportsExpiry(effectiveCategory) ? (draft.expiryDate.trim() || null) : null
  if (nextExpiry !== null && !isValidIsoDate(nextExpiry)) {
    return { patch: null, error: 'Expiry date must be a valid YYYY-MM-DD date.' }
  }
  if (nextIssue && nextExpiry && nextExpiry < nextIssue) {
    return { patch: null, error: 'Expiry date cannot be earlier than issue date.' }
  }
  if (nextExpiry !== (meta.expiry_date ?? null)) {
    patch.expiry_date = nextExpiry
  }

  let nextTaxYear: number | null = null
  if (supportsTaxYear(effectiveCategory)) {
    const rawYear = draft.taxYear.trim()
    if (rawYear) {
      if (!/^[0-9]{4}$/.test(rawYear)) {
        return { patch: null, error: 'Tax year must be a 4-digit year (YYYY).' }
      }
      const parsedYear = Number(rawYear)
      if (parsedYear < MIN_TAX_YEAR || parsedYear > MAX_TAX_YEAR) {
        return { patch: null, error: `Tax year must be between ${MIN_TAX_YEAR} and ${MAX_TAX_YEAR}.` }
      }
      nextTaxYear = parsedYear
    }
  }
  if (nextTaxYear !== (meta.tax_year ?? null)) {
    patch.tax_year = nextTaxYear
  }

  if (draft.remindersEnabled !== meta.reminders_enabled) {
    patch.reminders_enabled = draft.remindersEnabled
  }

  const confChanges: Partial<ConfirmationFlags> = {}
  const editedConfirmables = new Set<ConfirmableField>()
  if ('category' in patch) editedConfirmables.add('category')
  if ('issue_date' in patch) editedConfirmables.add('issue_date')
  if ('expiry_date' in patch) editedConfirmables.add('expiry_date')
  if ('tax_year' in patch) editedConfirmables.add('tax_year')

  for (const field of ['category', 'issue_date', 'expiry_date', 'tax_year'] as const) {
    if (editedConfirmables.has(field)) continue
    const want = draft.confirmations[field]
    if (want !== meta.confirmations[field]) {
      if (field === 'category' && want && !effectiveCategory) {
        return { patch: null, error: 'Select a category before confirming it.' }
      }
      confChanges[field] = want
    }
  }
  if (Object.keys(confChanges).length > 0) {
    patch.confirmations = confChanges
  }

  return Object.keys(patch).length > 0 ? { patch, error: null } : { patch: null, error: null }
}

export function describeConflictChanges(previous: DocumentDetail, latest: DocumentDetail): string[] {
  const changed: string[] = []
  if (previous.state !== latest.state) changed.push(`status (${stateLabel(latest.state)})`)
  if (previous.deleted_at !== latest.deleted_at) {
    changed.push(latest.deleted_at ? 'moved to trash' : 'restored from trash')
  }
  if (previous.metadata.display_name !== latest.metadata.display_name) changed.push('display name')
  if (previous.metadata.category !== latest.metadata.category) changed.push('category')
  if (previous.metadata.issue_date !== latest.metadata.issue_date) changed.push('issue date')
  if (previous.metadata.expiry_date !== latest.metadata.expiry_date) changed.push('expiry date')
  if (previous.metadata.tax_year !== latest.metadata.tax_year) changed.push('tax year')
  if (!sameStringList(previous.metadata.tags, latest.metadata.tags)) changed.push('tags')
  if (previous.metadata.reminders_enabled !== latest.metadata.reminders_enabled) changed.push('reminders')
  if (
    previous.metadata.confirmations.category !== latest.metadata.confirmations.category ||
    previous.metadata.confirmations.issue_date !== latest.metadata.confirmations.issue_date ||
    previous.metadata.confirmations.expiry_date !== latest.metadata.confirmations.expiry_date ||
    previous.metadata.confirmations.tax_year !== latest.metadata.confirmations.tax_year
  ) {
    changed.push('confirmations')
  }
  return changed
}
