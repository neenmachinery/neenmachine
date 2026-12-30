import { isWriteRefusal, UnknownWrite } from '../api'

type CandidateState =
  | 'observing'
  | 'matching'
  | 'review'
  | 'queued'
  | 'staging'
  | 'publishing'
  | 'imported'
  | 'blocked_space'
  | 'conflict'
  | 'failed'

type CandidateLocation = 'incoming' | 'staging' | 'review' | 'movies'
type CandidateFileKind = 'video' | 'subtitle'
type CapturePhase = 'source' | 'captured'
type PlanPhase = 'planned' | 'capturing' | 'captured' | 'prepared' | 'published'
type ReviewReason =
  | 'title_missing'
  | 'year_missing'
  | 'no_match'
  | 'ambiguous_match'
  | 'metadata_unavailable'
  | 'name_collision'
  | 'space_reserve'
  | 'source_changed'
  | 'move_failed'

type OutboxKind = 'jellyfin_refresh' | 'timeline_post'
type OutboxState = 'pending' | 'delivered'
type DeliverySummaryState = 'none' | 'pending' | 'delivered'

type CandidateFileSummary = {
  kind: CandidateFileKind
  name: string
  size: number
  capture_phase: CapturePhase
}

type CandidatePlanSummary = {
  normalized_title: string
  year: number
  target_relpath: string
  phase: PlanPhase
  created_at: string
}

type CandidateImportSummary = {
  id: string
  title: string
  year: number
  target_relpath: string
  imported_at: string
}

type DeliveryOutboxSummary = {
  kind: OutboxKind
  state: OutboxState
  attempts: number
  next_attempt_at: string
  last_error_code: string | null
  delivered_at: string | null
}

export type CandidateDetail = {
  id: string
  display_name: string
  state: CandidateState
  location: CandidateLocation
  version: number
  parsed_title: string | null
  parsed_year: number | null
  proposed_title: string | null
  proposed_year: number | null
  review_reason: ReviewReason | null
  proposed_target: string | null
  can_manual_import: boolean
  file_count: number
  files_truncated: boolean
  total_bytes: number
  files: CandidateFileSummary[]
  plan: CandidatePlanSummary | null
  import_record: CandidateImportSummary | null
  deliveries: DeliveryOutboxSummary[]
  delivery_state: DeliverySummaryState
  first_seen_at: string
  stable_since: string | null
  updated_at: string
}

type ManualImportPayload = {
  expected_version: number
  title: string
  year: number
}

export type ManualImportResponse = {
  status: 'queued'
  id: string
  state: 'queued'
  location: 'review'
  version: number
  parsed_title: string | null
  parsed_year: number | null
  proposed_title: string
  proposed_year: number
  review_reason: ReviewReason | null
  target_relpath: string
  plan_phase: 'planned'
  updated_at: string
}

export const MIN_MOVIE_YEAR = 1888
export const MAX_TITLE_CHARS = 255

export class MediaApiError extends Error {
  readonly status: number
  readonly code: string

  constructor(status: number, code: string, detail: string) {
    super(detail)
    this.name = 'MediaApiError'
    this.status = status
    this.code = code
  }
}

async function parseErrorBody(response: Response): Promise<{ code: string; detail: string }> {
  try {
    const body = (await response.json()) as { code?: unknown; detail?: unknown }
    const code = typeof body?.code === 'string' && body.code ? body.code : 'request_error'
    const detail = typeof body?.detail === 'string' && body.detail ? body.detail : `Request failed (${response.status}).`
    return { code, detail }
  } catch {
    return { code: 'request_error', detail: `Request failed (${response.status}).` }
  }
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

export async function fetchCandidateDetail(id: string, signal?: AbortSignal): Promise<CandidateDetail> {
  const response = await fetch(`/media/api/candidates/${encodeURIComponent(id)}`, { signal, cache: 'no-store' })
  if (!response.ok) {
    const { code, detail } = await parseErrorBody(response)
    throw new MediaApiError(response.status, code, detail)
  }
  const body = (await response.json()) as unknown
  if (!isObject(body) || typeof body.id !== 'string' || !Array.isArray(body.files)) {
    throw new Error('Unexpected candidate detail response from media service.')
  }
  return body as CandidateDetail
}

export async function queueCandidateImport(
  id: string,
  payload: ManualImportPayload,
): Promise<ManualImportResponse> {
  const response = await fetch(`/media/api/candidates/${encodeURIComponent(id)}/import`, {
    method: 'POST',
    cache: 'no-store',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  }).catch((cause) => {
    throw new UnknownWrite(cause)
  })

  if (response.status === 202) {
    const body = (await response.json().catch((cause) => {
      throw new UnknownWrite(cause)
    })) as unknown
    if (!isObject(body) || body.status !== 'queued' || typeof body.version !== 'number') {
      throw new UnknownWrite(new Error('Unexpected queued response'))
    }
    return body as ManualImportResponse
  }

  if (isWriteRefusal(response.status)) {
    const { code, detail } = await parseErrorBody(response)
    throw new MediaApiError(response.status, code, detail)
  }

  const { detail } = await parseErrorBody(response)
  throw new UnknownWrite(new Error(detail))
}

export function isSafeExternalHttpUrl(raw: string | null | undefined): raw is string {
  if (!raw) return false
  try {
    const parsed = new URL(raw)
    return (parsed.protocol === 'http:' || parsed.protocol === 'https:') && !parsed.username && !parsed.password
  } catch {
    return false
  }
}

const BINARY_UNITS = ['B', 'KiB', 'MiB', 'GiB', 'TiB'] as const

export function formatBinaryBytes(bytes: number | null): string {
  if (bytes === null || !Number.isFinite(bytes)) return 'Unavailable'
  const sign = bytes < 0 ? '-' : ''
  const abs = Math.abs(bytes)
  if (abs < 1024) return `${sign}${Math.round(abs)} B`
  const power = Math.min(Math.floor(Math.log(abs) / Math.log(1024)), BINARY_UNITS.length - 1)
  const scaled = abs / 1024 ** power
  const formatted = scaled >= 100 || Number.isInteger(scaled) ? scaled.toFixed(0) : scaled.toFixed(1)
  return `${sign}${formatted.replace(/\.0$/, '')} ${BINARY_UNITS[power]}`
}

export function candidateStateLabel(state: CandidateState): string {
  switch (state) {
    case 'review':
      return 'needs review'
    case 'queued':
      return 'queued'
    case 'blocked_space':
      return 'blocked: space'
    case 'conflict':
      return 'conflict'
    case 'imported':
      return 'imported'
    case 'staging':
      return 'staging'
    case 'publishing':
      return 'publishing'
    case 'observing':
      return 'observing'
    case 'matching':
      return 'matching'
    case 'failed':
      return 'failed'
  }
}

const REVIEW_REASON_LABELS: Record<ReviewReason, string> = {
  title_missing: 'Title could not be parsed from the filename.',
  year_missing: 'Release year is missing or out of range.',
  no_match: 'No exact title and year match found in Jellyfin metadata.',
  ambiguous_match: 'Multiple matching movies were returned; confirm exact title and year.',
  metadata_unavailable: 'Metadata lookup was unavailable when scanned.',
  name_collision: 'A movie folder with that title and year already exists in the library.',
  space_reserve: 'Media volume free space dropped below the reserve floor.',
  source_changed: 'Source files changed or disappeared during observation or capture.',
  move_failed: 'Same-volume move could not complete cleanly.',
}

export function reviewReasonLabel(reason: ReviewReason | null): string | null {
  if (!reason) return null
  return REVIEW_REASON_LABELS[reason] ?? reason.replaceAll('_', ' ')
}

export function outboxKindLabel(kind: OutboxKind): string {
  return kind === 'jellyfin_refresh' ? 'Jellyfin library refresh' : 'Timeline post'
}

const OUTBOX_ERROR_LABELS: Record<string, string> = {
  destination_mount_unavailable: 'Media volume unavailable for verification',
  destination_mismatch: 'Published folder could not be verified',
  jellyfin_api_origin_invalid: 'Jellyfin loopback origin is invalid',
  jellyfin_api_key_missing: 'Jellyfin API key is not configured',
  jellyfin_api_key_invalid: 'Jellyfin API key is invalid',
  jellyfin_auth_failed: 'Jellyfin rejected the API key',
  jellyfin_redirect_rejected: 'Jellyfin redirected unexpectedly',
  jellyfin_timeout: 'Jellyfin request timed out',
  jellyfin_unreachable: 'Jellyfin is unreachable on loopback',
  jellyfin_http_error: 'Jellyfin returned an HTTP error',
  timeline_not_configured: 'Timeline endpoint is not configured',
  timeline_invalid_host: 'Timeline endpoint host is invalid',
  timeline_auth_failed: 'Timeline rejected the request',
  timeline_not_found: 'Timeline endpoint not found',
  timeline_idempotency_conflict: 'Timeline idempotency key conflicted',
  timeline_rejected: 'Timeline rejected the post payload',
  timeline_redirect_rejected: 'Timeline redirected unexpectedly',
  timeline_timeout: 'Timeline request timed out',
  timeline_unreachable: 'Timeline service is unreachable',
  timeline_http_error: 'Timeline returned an HTTP error',
  timeline_response_too_large: 'Timeline response exceeded size limit',
  timeline_invalid_response: 'Timeline returned an invalid response',
  delivery_error: 'Delivery retry scheduled',
}

export function outboxErrorLabel(code: string | null): string | null {
  if (!code) return null
  return OUTBOX_ERROR_LABELS[code] ?? code.replaceAll('_', ' ')
}

export function mediaErrorMessage(error: unknown): string {
  if (error instanceof UnknownWrite) return error.message
  if (error instanceof MediaApiError) {
    switch (error.code) {
      case 'version_conflict':
        return 'This item changed on the server while you were editing. Review the latest state below; your draft is preserved.'
      case 'already_queued':
        return 'This item is already queued for import.'
      case 'invalid_state_transition':
      case 'candidate_not_importable':
      case 'plan_already_exists':
        return 'This item is no longer awaiting manual review import.'
      case 'name_collision':
        return 'A movie folder with that title and year is already claimed. Adjust the title or year and try again.'
      case 'invalid_title':
        return 'Enter a valid movie title without slashes or control characters.'
      case 'invalid_year':
        return `Enter a four-digit release year between ${MIN_MOVIE_YEAR} and ${new Date().getFullYear() + 1}.`
      case 'invalid_target_name':
        return 'That title and year cannot form a safe library folder name. Adjust the title and try again.'
      case 'candidate_not_found':
        return 'This candidate was not found.'
      case 'forbidden':
        return 'Request was blocked by origin protection. Reload the page and retry.'
      default:
        return error.message
    }
  }
  return error instanceof Error ? error.message : 'Request could not be completed.'
}

export function candidateHeadline(item: Pick<CandidateDetail, 'proposed_title' | 'parsed_title' | 'display_name'>): string {
  return item.proposed_title || item.parsed_title || item.display_name
}

export function maxMovieYear(): number {
  return new Date().getFullYear() + 1
}

export function parseDraftYear(raw: string): { valid: true; year: number } | { valid: false; message: string } {
  const trimmed = raw.trim()
  const maxYear = maxMovieYear()
  if (!/^\d{4}$/.test(trimmed)) {
    return { valid: false, message: `Enter a four-digit release year between ${MIN_MOVIE_YEAR} and ${maxYear}.` }
  }
  const year = Number(trimmed)
  if (!Number.isInteger(year) || year < MIN_MOVIE_YEAR || year > maxYear) {
    return { valid: false, message: `Release year must be between ${MIN_MOVIE_YEAR} and ${maxYear}.` }
  }
  return { valid: true, year }
}

type LibraryRowState = 'waiting' | 'importing' | 'imported' | 'review'
type LinkState = 'pending' | 'ready' | 'unavailable'

export type LibraryRow = {
  id: string
  title: string
  year: number | null
  state: LibraryRowState
  issue: string | null
  version: number
  can_remove: boolean
  link_state: LinkState | null
  jellyfin_url: string | null
  file_count: number
  total_bytes: number
  /** The library folder (imported) or the planned one (importing); null on review and waiting rows. */
  folder: string | null
  imported_at: string | null
  /** Importing and imported rows only: their pane-less row lists the files. */
  files: { kind: CandidateFileKind; name: string }[]
  files_truncated: boolean
  /** Each post-import delivery still pending after a failed attempt. */
  delivery_problems: { kind: OutboxKind; code: string; next_attempt_at: string }[]
}

type LibrarySection = { items: LibraryRow[]; next_after: string | null }

export type LibraryPage = {
  review: LibrarySection
  library: LibrarySection
  jellyfin_home_url: string | null
}

async function getJson(url: string, signal?: AbortSignal): Promise<unknown> {
  const response = await fetch(url, { signal, cache: 'no-store' })
  if (!response.ok) {
    const { code, detail } = await parseErrorBody(response)
    throw new MediaApiError(response.status, code, detail)
  }
  return (await response.json()) as unknown
}

export async function fetchLibrary(
  { reviewAfter, libraryAfter, limit }: { reviewAfter?: string | null; libraryAfter?: string | null; limit?: number } = {},
  signal?: AbortSignal,
): Promise<LibraryPage> {
  const params = new URLSearchParams()
  if (reviewAfter) params.set('review_after', reviewAfter)
  if (libraryAfter) params.set('library_after', libraryAfter)
  if (limit !== undefined) params.set('limit', String(limit))
  const query = params.toString()
  const body = await getJson(`/media/api/library${query ? `?${query}` : ''}`, signal)
  if (!isObject(body) || !isObject(body.review) || !isObject(body.library)) {
    throw new Error('Unexpected library response from media service.')
  }
  return body as LibraryPage
}

export type MediaStatus = {
  root: { readiness: 'ready' | 'blocked'; reason: string | null }
  capacity: { state: 'ready' | 'warning' | 'blocked' | 'unknown'; free_bytes: number | null; reserve_bytes: number | null }
  jellyfin: {
    state: 'reachable' | 'unreachable' | 'auth_failed' | 'unconfigured' | 'misconfigured'
    web_url_state: 'configured' | 'missing' | 'invalid'
  }
}

export async function fetchMediaStatus(signal?: AbortSignal): Promise<MediaStatus> {
  const body = await getJson('/media/api/status', signal)
  if (!isObject(body) || !isObject(body.root) || !isObject(body.capacity) || !isObject(body.jellyfin)) {
    throw new Error('Unexpected status response from media service.')
  }
  return body as MediaStatus
}

export type MediaProblem = { tone: 'danger' | 'warn'; text: string }

// What each media root reason (services/media mount.py and config.py) means, and the step that fixes it.
const ROOT_PROBLEMS: Record<string, readonly [cause: string, next: string]> = {
  volume_unmounted: ["The media drive isn't connected", 'Connect the drive, then retry.'],
  root_missing: ["The media folder isn't there", 'Connect the media drive (run media-init on the host for a new drive), then retry.'],
  volume_locked: ['The media drive is locked', 'Unlock the drive on the host, then retry.'],
  volume_read_only: ['The media drive is mounted read-only', 'Mount it with write access on the host, then retry.'],
  volume_uuid_mismatch: ["The connected drive isn't the expected media drive", 'Connect the media drive, then retry.'],
  volume_uuid_unavailable: ["The media drive's identity can't be read", 'Retry; if it stays, reconnect the drive.'],
  diskutil_unavailable: ["The media drive's identity can't be read", 'Retry; if it stays, reconnect the drive.'],
  boot_volume: ['The media folder is on the startup disk', 'Point the media folder setting at the media drive, then retry.'],
  root_outside_mount: ["The media folder setting isn't on the media drive", 'Point the media folder setting at the media drive, then retry.'],
  device_mismatch: ["The media folder isn't on the media drive", 'Point the media folder setting at a folder on the media drive, then retry.'],
  root_symlink: ['The media folder path goes through a symlink', 'Point the media folder setting at the real folder, then retry.'],
  root_not_directory: ["Part of the media folder path isn't a folder", 'Fix the media folder setting, then retry.'],
  parent_missing: ["The folder that holds the media folder isn't there", 'Connect the media drive, or fix the media folder setting, then retry.'],
  root_inaccessible: ["The media folder can't be read", 'Give the media service access to the drive on the host, then retry.'],
  root_path_invalid: ['The media folder setting is invalid', 'Fix it in the host settings, then retry.'],
  volume_uuid_missing: ['The media drive setting is missing', 'Set it in the host settings, then retry.'],
  volume_uuid_invalid: ['The media drive setting is invalid', 'Fix it in the host settings, then retry.'],
  unsupported_platform: ["The media drive can't be checked on this host", 'Run media on the macOS host.'],
}
// Every other reason is the layout inside the media folder (a missing, extra, or wrong folder in it).
const LAYOUT_PROBLEM = ["The media folder on the drive isn't set up as expected", 'Check it with media-init on the host, then retry.'] as const

function rootProblem(reason: string | null): string {
  const [cause, next] = reason === null ? ["The media drive isn't available", 'Check the drive, then retry.'] : ROOT_PROBLEMS[reason] ?? LAYOUT_PROBLEM
  return `${cause}, so imports and uploads are paused. ${next}`
}

/** True while the drive refuses imports and uploads (media answers an upload with 503 or 507); its problem is first. */
export function drivePaused({ root, capacity }: Pick<MediaStatus, 'root' | 'capacity'>): boolean {
  return root.readiness !== 'ready' || capacity.state === 'blocked' || capacity.state === 'unknown'
}

/** What is wrong with the drive or Jellyfin, worst first; empty when all is well. */
export function mediaProblems({ root, capacity, jellyfin }: MediaStatus): MediaProblem[] {
  const problems: MediaProblem[] = []
  const free = formatBinaryBytes(capacity.free_bytes)
  const reserve = formatBinaryBytes(capacity.reserve_bytes)
  const driveBlocked = drivePaused({ root, capacity })
  if (root.readiness !== 'ready') {
    problems.push({ tone: 'danger', text: rootProblem(root.reason) })
  } else if (capacity.state === 'blocked') {
    problems.push({ tone: 'danger', text: `The media drive has ${free} free, below the ${reserve} it keeps free, so imports and uploads are paused. Free up space, then retry.` })
  } else if (capacity.state === 'unknown') {
    problems.push({ tone: 'danger', text: "Free space on the media drive can't be read, so imports and uploads are paused." })
  } else if (capacity.state === 'warning') {
    problems.push({ tone: 'warn', text: `The media drive is low on space: ${free} free. Imports pause below ${reserve}.` })
  }
  // Matching searches Jellyfin, so while it can't answer new files go to Needs review and
  // stay there (nothing retries them). While the drive is blocked nothing imports at all.
  if (jellyfin.state !== 'reachable') {
    const cause = {
      unreachable: "Jellyfin isn't reachable",
      auth_failed: 'Jellyfin rejected its API key',
      unconfigured: 'Jellyfin has no API key set',
      misconfigured: 'The Jellyfin settings are invalid',
    }[jellyfin.state]
    const until = jellyfin.state === 'unreachable' ? 'it is back' : 'that is fixed'
    problems.push({
      tone: 'warn',
      text: driveBlocked
        ? `${cause}, so library refreshes wait until ${until}.`
        : `${cause}, so new files go to Needs review to import by hand, and library refreshes wait until ${until}.`,
    })
  }
  if (jellyfin.web_url_state !== 'configured') {
    problems.push({ tone: 'warn', text: `Jellyfin links are off: its web address is ${jellyfin.web_url_state === 'missing' ? 'not set' : 'invalid'}.` })
  }
  return problems
}

export type LibrarySectionKey = 'review' | 'library'
export const LIBRARY_PAGE = 30
const MAX_LIBRARY_LIMIT = 100

export type LibraryWindow = {
  size: number
  items: LibraryRow[]
  next_after: string | null
  jellyfin_home_url: string | null
}

// The query for one section's window; `size` is read when each fetch starts.
export function libraryWindowQuery(section: LibrarySectionKey, size: { current: number }) {
  return {
    queryKey: ['media', 'library', section] as const,
    queryFn: ({ signal }: { signal?: AbortSignal }) => fetchLibraryWindow(section, size.current, signal),
  }
}

// One section's loaded window, read again from its first row on every refresh: the
// newest `size` rows by keyset, so a poll updates every loaded row without collapsing
// the window to page one, and a cursor is only ever used inside the read that made it.
export async function fetchLibraryWindow(section: LibrarySectionKey, size: number, signal?: AbortSignal): Promise<LibraryWindow> {
  const items: LibraryRow[] = []
  const seen = new Set<string>()
  let after: string | null = null
  let home: string | null = null
  for (;;) {
    const limit = Math.min(MAX_LIBRARY_LIMIT, size - items.length)
    const page = await fetchLibrary(section === 'review' ? { reviewAfter: after, limit } : { libraryAfter: after, limit }, signal)
    home = page.jellyfin_home_url
    for (const row of page[section].items) if (!seen.has(row.id)) { seen.add(row.id); items.push(row) }
    after = page[section].next_after
    if (!after || items.length >= size) return { size, items, next_after: after, jellyfin_home_url: home }
  }
}

const ISSUE_LABELS: Record<string, string> = {
  title_missing: 'Needs a title',
  year_missing: 'Needs a year',
  no_match: 'No match found',
  ambiguous_match: 'More than one match',
  metadata_unavailable: 'Match lookup failed',
  name_collision: 'Already in the library',
  space_reserve: 'Not enough room to import',
  source_changed: 'Files changed while importing',
  move_failed: 'Move failed',
  conflict: 'Files changed while importing',
  failed: 'Import failed',
  removal_pending: "Removal didn't finish",
  media_changed: 'Files changed on disk and were kept',
}

export function issueLabel(issue: string | null): string | null {
  if (!issue) return null
  return ISSUE_LABELS[issue] ?? issue.replaceAll('_', ' ')
}

/** Permanent removal. Resolves only once the server confirms the bytes and record are gone. */
export async function removeCandidate(id: string, version: number): Promise<void> {
  const response = await fetch(`/media/api/candidates/${encodeURIComponent(id)}`, {
    method: 'DELETE',
    cache: 'no-store',
    headers: { 'If-Match': `"${version}"` },
  }).catch((cause) => {
    throw new UnknownWrite(cause)
  })
  if (response.status === 204) return
  const { code, detail } = await parseErrorBody(response)
  // A refusal, or a known retryable state: nothing was confirmed either way.
  if (isWriteRefusal(response.status) || code === 'removal_pending' || code === 'media_unavailable') {
    throw new MediaApiError(response.status, code, detail)
  }
  throw new UnknownWrite(new Error(detail))
}

// --- browser upload ------------------------------------------------------------------

export type UploadSession = {
  id: string
  // `outcome_unknown`: a finish was interrupted and the file could not be traced.
  state: 'receiving' | 'publishing' | 'complete' | 'outcome_unknown'
  size: number | null
  offset: number | null
  expires_at: string
  candidate_id: string | null
}

export class UploadHttpError extends MediaApiError {
  readonly offset: number | null
  readonly retryAfter: number | null

  constructor(status: number, code: string, detail: string, offset: number | null, retryAfter: number | null) {
    super(status, code, detail)
    this.offset = offset
    this.retryAfter = retryAfter
  }
}

async function uploadError(response: Response): Promise<UploadHttpError> {
  let code = 'request_error'
  let detail = `Request failed (${response.status}).`
  let offset: number | null = null
  try {
    const body = (await response.json()) as Record<string, unknown>
    if (typeof body.code === 'string') code = body.code
    if (typeof body.detail === 'string') detail = body.detail
    if (typeof body.offset === 'number') offset = body.offset
  } catch {
    // fixed fallback copy
  }
  const retry = Number(response.headers.get('retry-after'))
  return new UploadHttpError(response.status, code, detail, offset, Number.isFinite(retry) && retry > 0 ? retry : null)
}

async function uploadCall(url: string, init: RequestInit): Promise<UploadSession> {
  const response = await fetch(url, { cache: 'no-store', ...init })
  if (!response.ok) throw await uploadError(response)
  return (await response.json()) as UploadSession
}

export function createUpload(clientId: string, file: File): Promise<UploadSession> {
  return uploadCall('/media/api/uploads', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ client_id: clientId, name: file.name, size: file.size }),
  })
}

export function readUpload(id: string): Promise<UploadSession> {
  return uploadCall(`/media/api/uploads/${encodeURIComponent(id)}`, { method: 'GET' })
}

export function completeUpload(id: string): Promise<UploadSession> {
  return uploadCall(`/media/api/uploads/${encodeURIComponent(id)}/complete`, { method: 'POST' })
}

// Cancel by client UUID: the server fences the UUID (a later create with it is refused)
// whether or not a create ever arrived, and drops its partial.
// Resolves only on 204; every other answer (a 410 fence included) is an error with its status.
export async function abortUploadByClient(clientId: string): Promise<void> {
  const response = await fetch(`/media/api/uploads/by-client/${encodeURIComponent(clientId)}`, { method: 'DELETE', cache: 'no-store' })
  if (response.status === 204) return
  throw await uploadError(response)
}

// One counted chunk: File.slice + Upload-Offset/Upload-Length; the browser owns HTTP framing.
export function sendChunk(
  id: string,
  blob: Blob,
  offset: number,
  { onProgress, signal }: { onProgress: (sent: number) => void; signal: AbortSignal },
): Promise<UploadSession> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest()
    xhr.open('PATCH', `/media/api/uploads/${encodeURIComponent(id)}`)
    xhr.setRequestHeader('Content-Type', 'application/octet-stream')
    xhr.setRequestHeader('Upload-Offset', String(offset))
    xhr.setRequestHeader('Upload-Length', String(blob.size))
    xhr.timeout = 10 * 60 * 1000
    xhr.upload.onprogress = (event) => onProgress(event.loaded)
    const abort = () => xhr.abort()
    signal.addEventListener('abort', abort, { once: true })
    const done = () => signal.removeEventListener('abort', abort)
    xhr.onload = () => {
      done()
      const response = new Response(xhr.responseText, {
        status: xhr.status,
        headers: { 'retry-after': xhr.getResponseHeader('Retry-After') ?? '' },
      })
      if (xhr.status === 200) resolve(JSON.parse(xhr.responseText) as UploadSession)
      else void uploadError(response).then(reject)
    }
    xhr.onerror = () => { done(); reject(new TypeError('network')) }
    xhr.ontimeout = () => { done(); reject(new TypeError('timeout')) }
    xhr.onabort = () => { done(); reject(new DOMException('aborted', 'AbortError')) }
    xhr.send(blob)
  })
}
