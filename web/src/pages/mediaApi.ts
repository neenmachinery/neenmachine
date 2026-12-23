import { isWriteRefusal, UnknownWrite } from '../api'

export type ReadinessState = 'ready' | 'warning' | 'blocked' | 'degraded'
export type RootReadiness = 'ready' | 'blocked'
export type CapacityState = 'ready' | 'warning' | 'blocked' | 'unknown'
export type JellyfinReachability = 'reachable' | 'unreachable' | 'auth_failed' | 'unconfigured' | 'misconfigured'
export type CredentialState = 'configured' | 'missing' | 'invalid'

export type CandidateState =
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

export type CandidateLocation = 'incoming' | 'staging' | 'review' | 'movies'
export type CandidateFileKind = 'video' | 'subtitle'
export type CapturePhase = 'source' | 'captured'
export type PlanPhase = 'planned' | 'capturing' | 'captured' | 'prepared' | 'published'
export type ReviewReason =
  | 'title_missing'
  | 'year_missing'
  | 'no_match'
  | 'ambiguous_match'
  | 'metadata_unavailable'
  | 'name_collision'
  | 'space_reserve'
  | 'source_changed'
  | 'move_failed'

export type OutboxKind = 'jellyfin_refresh' | 'timeline_post'
export type OutboxState = 'pending' | 'delivered'
export type DeliverySummaryState = 'none' | 'pending' | 'delivered'

export type MediaStatus = {
  status: 'ok'
  readiness: ReadinessState
  reasons: string[]
  root: {
    readiness: RootReadiness
    reason: string | null
    layout_verified: boolean
  }
  capacity: {
    state: CapacityState
    free_bytes: number | null
    reserve_bytes: number | null
    warning_bytes: number | null
    headroom_bytes: number | null
    external_copy_notice: string
  }
  jellyfin: {
    state: JellyfinReachability
    reason: string | null
    api_key_configured: boolean
    web_url: string | null
    web_url_state: CredentialState
  }
  candidate_counts: Record<string, number>
  delivery: {
    pending_count: number
    oldest_pending_at: string | null
  }
}

export type CandidateFileSummary = {
  kind: CandidateFileKind
  name: string
  size: number
  capture_phase: CapturePhase
}

export type CandidatePlanSummary = {
  normalized_title: string
  year: number
  target_relpath: string
  phase: PlanPhase
  created_at: string
}

export type CandidateImportSummary = {
  id: string
  title: string
  year: number
  target_relpath: string
  imported_at: string
}

export type DeliveryOutboxSummary = {
  kind: OutboxKind
  state: OutboxState
  attempts: number
  next_attempt_at: string
  last_error_code: string | null
  delivered_at: string | null
}

export type CandidateSummary = {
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
  subtitle_count: number
  total_bytes: number
  delivery_state: DeliverySummaryState
  first_seen_at: string
  updated_at: string
}

export type CandidateListPage = {
  items: CandidateSummary[]
  total: number
  limit: number
  offset: number
  has_more: boolean
  states: CandidateState[]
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

export type ManualImportPayload = {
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

export const DEFAULT_EXTERNAL_COPY_NOTICE =
  'The importer stops below the reserve. Copies made outside the importer can still fill this disk.'

export const MIN_MOVIE_YEAR = 1888
export const MAX_TITLE_CHARS = 255
export const CANDIDATES_PAGE_SIZE = 50

export type MediaFilterKey = 'actionable' | 'review' | 'queued' | 'issues' | 'imported'

export const MEDIA_FILTERS: readonly {
  key: MediaFilterKey
  label: string
  states: readonly CandidateState[]
}[] = [
  { key: 'actionable', label: 'Actionable', states: ['review', 'queued', 'blocked_space', 'conflict'] },
  { key: 'review', label: 'Review', states: ['review'] },
  { key: 'queued', label: 'Queued', states: ['queued'] },
  { key: 'issues', label: 'Blocked & conflict', states: ['blocked_space', 'conflict'] },
  { key: 'imported', label: 'Imported', states: ['imported'] },
]

export function parseMediaFilter(raw: string | null): MediaFilterKey {
  if (raw && MEDIA_FILTERS.some((item) => item.key === raw)) return raw as MediaFilterKey
  return 'actionable'
}

export function statesForFilter(key: MediaFilterKey): readonly CandidateState[] {
  return MEDIA_FILTERS.find((item) => item.key === key)?.states ?? MEDIA_FILTERS[0].states
}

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

export async function fetchMediaStatus(signal?: AbortSignal): Promise<MediaStatus> {
  const response = await fetch('/media/api/status', { signal, cache: 'no-store' })
  if (!response.ok) {
    const { code, detail } = await parseErrorBody(response)
    throw new MediaApiError(response.status, code, detail)
  }
  const body = (await response.json()) as unknown
  if (!isObject(body) || !isObject(body.capacity) || !isObject(body.root) || !isObject(body.jellyfin)) {
    throw new Error('Unexpected status response from media service.')
  }
  return body as MediaStatus
}

export async function fetchCandidates({
  states,
  limit = CANDIDATES_PAGE_SIZE,
  offset = 0,
  signal,
}: {
  states: readonly CandidateState[]
  limit?: number
  offset?: number
  signal?: AbortSignal
}): Promise<CandidateListPage> {
  const params = new URLSearchParams()
  if (states.length > 0) params.set('state', states.join(','))
  params.set('limit', String(limit))
  params.set('offset', String(offset))
  const response = await fetch(`/media/api/candidates?${params.toString()}`, { signal, cache: 'no-store' })
  if (!response.ok) {
    const { code, detail } = await parseErrorBody(response)
    throw new MediaApiError(response.status, code, detail)
  }
  const body = (await response.json()) as unknown
  if (!isObject(body) || !Array.isArray(body.items) || typeof body.total !== 'number') {
    throw new Error('Unexpected candidate list response from media service.')
  }
  return body as CandidateListPage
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

export function readinessTone(state: ReadinessState): 'good' | 'warn' | 'bad' | 'neutral' {
  switch (state) {
    case 'ready':
      return 'good'
    case 'warning':
    case 'degraded':
      return 'warn'
    case 'blocked':
      return 'bad'
  }
}

export function readinessLabel(state: ReadinessState): string {
  switch (state) {
    case 'ready':
      return 'ready'
    case 'warning':
      return 'warning'
    case 'blocked':
      return 'blocked'
    case 'degraded':
      return 'degraded'
  }
}

export function capacityTone(state: CapacityState): 'good' | 'warn' | 'bad' | 'neutral' {
  switch (state) {
    case 'ready':
      return 'good'
    case 'warning':
      return 'warn'
    case 'blocked':
      return 'bad'
    case 'unknown':
      return 'neutral'
  }
}

export function candidateStateTone(state: CandidateState): 'good' | 'warn' | 'bad' | 'neutral' {
  switch (state) {
    case 'imported':
      return 'good'
    case 'review':
      return 'warn'
    case 'blocked_space':
    case 'conflict':
    case 'failed':
      return 'bad'
    default:
      return 'neutral'
  }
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

export function locationLabel(location: CandidateLocation): string {
  switch (location) {
    case 'incoming':
      return 'incoming'
    case 'staging':
      return 'staging'
    case 'review':
      return 'review folder'
    case 'movies':
      return 'movies library'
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

const REVIEW_REASON_SHORT: Record<ReviewReason, string> = {
  title_missing: 'title missing',
  year_missing: 'year missing',
  no_match: 'no match',
  ambiguous_match: 'ambiguous match',
  metadata_unavailable: 'metadata unavailable',
  name_collision: 'name collision',
  space_reserve: 'low disk space',
  source_changed: 'source changed',
  move_failed: 'move failed',
}

export function reviewReasonShort(reason: ReviewReason | null): string | null {
  if (!reason) return null
  return REVIEW_REASON_SHORT[reason] ?? reason.replaceAll('_', ' ')
}

const ROOT_REASON_LABELS: Record<string, string> = {
  volume_uuid_missing: 'Expected media volume UUID is not configured.',
  volume_uuid_mismatch: 'Mounted volume UUID does not match the configured media volume.',
  root_unmounted: 'Configured media volume is not currently mounted.',
  root_missing: 'Media root directory does not exist on the mounted volume.',
  root_is_boot_volume: 'Configured media root resolved to the boot volume and was refused.',
  layout_missing: 'Required incoming/review/staging/Movies directories are not initialized.',
  symlink_rejected: 'A symlink was detected in the media root layout.',
  device_mismatch: 'A media subdirectory is on a different device than the media root.',
}

export function rootReasonLabel(reason: string | null): string {
  if (!reason) return 'Media volume check failed.'
  return ROOT_REASON_LABELS[reason] ?? `Media volume check reported ${reason.replaceAll('_', ' ')}.`
}

export function jellyfinStateLabel(state: JellyfinReachability): string {
  switch (state) {
    case 'reachable':
      return 'reachable'
    case 'unreachable':
      return 'unreachable'
    case 'auth_failed':
      return 'auth failed'
    case 'unconfigured':
      return 'not configured'
    case 'misconfigured':
      return 'misconfigured'
  }
}

export function jellyfinStateTone(state: JellyfinReachability): 'good' | 'warn' | 'bad' | 'neutral' {
  switch (state) {
    case 'reachable':
      return 'good'
    case 'unconfigured':
      return 'neutral'
    case 'unreachable':
      return 'warn'
    case 'auth_failed':
    case 'misconfigured':
      return 'bad'
  }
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

export function candidateHeadline(item: Pick<CandidateSummary, 'proposed_title' | 'parsed_title' | 'display_name'>): string {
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
