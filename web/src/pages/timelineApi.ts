import { infiniteQueryOptions, queryOptions } from '@tanstack/react-query'
import { readJson } from '../api'

export const TIMELINE_BASE = '/timeline'
export const TIMELINE_API = `${TIMELINE_BASE}/api`
export const MAX_PROFILES = 200
export const DEFAULT_POST_LIMIT = 20
export const MAX_POST_LIMIT = 50
export const MAX_REPLIES = 100
export const MAX_DISPLAY_NAME_LEN = 80
export const MAX_BIO_LEN = 160
export const MAX_BODY_LEN = 280
export const MAX_LINKS = 4
export const MAX_URL_LEN = 2048
export const MAX_MEDIA = 4
export const MAX_ALT_LEN = 500

const HANDLE_RE = /^[a-z0-9_]{1,30}$/
const HEX32_RE = /^[0-9a-f]{32}$/
const CURSOR_RE = /^[A-Za-z0-9_-]{1,64}$/
const ISO_STAMP_RE = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/
const DISALLOWED_URL_CHAR_RE = /[\\\p{Cc}\p{Cf}\p{Cs}\p{Z}]/u
const HTTP_URL_PREFIX_RE = /^[Hh][Tt][Tt][Pp][Ss]?:\/\/([^/?#]+)/
const PORT_RE = /^[1-9][0-9]{0,4}$/
const IPV4_OCTET_RE = /^(?:0|[1-9][0-9]{0,2})$/
const IPV6_HEX_RE = /^[0-9A-Fa-f]{1,4}$/
const HOST_LABEL_RE = /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$/
const NUMERIC_LABEL_RE = /^(?:[0-9]+|0[xX][0-9A-Fa-f]*)$/

export type TimelineProfileSummary = {
  handle: string
  display_name: string
  avatar_artifact_id: string | null
  avatar_url: string | null
}

export type TimelineProfile = TimelineProfileSummary & {
  bio: string
  version: number
  created_at: string
  updated_at: string
}

export type TimelineProfileList = {
  profiles: TimelineProfile[]
}

export type TimelinePostMedia = {
  artifact_id: string
  alt: string
  raw_url: string
}

export type TimelineReplySummary = {
  id: string
  profile: TimelineProfileSummary
  body: string
  created_at: string
}

export type TimelinePost = {
  id: string
  profile: TimelineProfileSummary
  body: string
  links: string[]
  media: TimelinePostMedia[]
  reply_to: TimelineReplySummary | null
  created_at: string
}

export type TimelinePostPage = {
  posts: TimelinePost[]
  next_cursor: string | null
}

export type TimelinePostDetail = {
  post: TimelinePost
  parent: TimelinePost | null
  replies: TimelinePost[]
  reply_count: number
}

export type TimelineErrorKind = 'not_found' | 'invalid' | 'unavailable' | 'unexpected'

export class TimelineApiError extends Error {
  readonly status: number | null
  readonly code: string
  readonly kind: TimelineErrorKind
  readonly retryable: boolean

  constructor(
    kind: TimelineErrorKind,
    message: string,
    options: { status?: number | null; code?: string; retryable?: boolean; cause?: unknown } = {},
  ) {
    super(message, { cause: options.cause })
    this.name = 'TimelineApiError'
    this.kind = kind
    this.status = options.status ?? null
    this.code = options.code ?? kind
    this.retryable = options.retryable ?? (kind === 'unavailable' || kind === 'unexpected')
  }
}

export function isAbortError(error: unknown): boolean {
  return error instanceof Error && error.name === 'AbortError'
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function codePointLength(value: string): number {
  let count = 0
  for (const _ of value) count++
  return count
}

function isBoundedString(value: unknown, min: number, max: number): value is string {
  if (typeof value !== 'string') return false
  const len = codePointLength(value)
  return len >= min && len <= max
}

export function isHandle(value: unknown): value is string {
  return typeof value === 'string' && HANDLE_RE.test(value)
}

export function isHex32(value: unknown): value is string {
  return typeof value === 'string' && HEX32_RE.test(value)
}

export function isCursor(value: unknown): value is string {
  return typeof value === 'string' && CURSOR_RE.test(value)
}

export function isTimestamp(value: unknown): value is string {
  return typeof value === 'string' && ISO_STAMP_RE.test(value) && Number.isFinite(Date.parse(value))
}

export function expectedArtifactRawUrl(artifactId: string): string {
  return `/artifacts/api/files/${artifactId}/raw`
}

function isValidPort(value: string): boolean {
  return PORT_RE.test(value) && Number(value) <= 65535
}

function isValidIpv4(value: string): boolean {
  const parts = value.split('.')
  return parts.length === 4 && parts.every((part) => IPV4_OCTET_RE.test(part) && Number(part) <= 255)
}

function isValidIpv6(value: string): boolean {
  if (value.length === 0) return false
  const halves = value.split('::')
  if (halves.length > 2) return false
  const compressed = halves.length === 2
  const left = halves[0] ? halves[0].split(':') : []
  const right = compressed && halves[1] ? halves[1].split(':') : []
  let tail = compressed ? right : left
  let groups = 0
  if (tail.length > 0 && tail[tail.length - 1].includes('.')) {
    if (!isValidIpv4(tail[tail.length - 1])) return false
    tail = tail.slice(0, -1)
    groups += 2
  }
  const hexGroups = compressed ? [...left, ...tail] : tail
  if (!hexGroups.every((part) => IPV6_HEX_RE.test(part))) return false
  groups += hexGroups.length
  return compressed ? groups < 8 : groups === 8
}

function isValidHostname(value: string): boolean {
  const host = value.endsWith('.') ? value.slice(0, -1) : value
  if (host.length < 1 || host.length > 253) return false
  const labels = host.split('.')
  if (!labels.every((label) => HOST_LABEL_RE.test(label))) return false
  return !NUMERIC_LABEL_RE.test(labels[labels.length - 1])
}

// Validate an absolute http(s) URL using the shared lexical wire contract
// (mirrored identically in services/timeline/src/nm_svc_timeline/model.py).
export function isSafeHttpUrl(value: unknown): value is string {
  if (!isBoundedString(value, 1, MAX_URL_LEN)) return false
  if (DISALLOWED_URL_CHAR_RE.test(value)) return false
  const match = HTTP_URL_PREFIX_RE.exec(value)
  if (match === null) return false
  const authority = match[1]
  if (authority.includes('@')) return false
  if (authority.startsWith('[')) {
    const close = authority.indexOf(']')
    if (close === -1) return false
    const host = authority.slice(1, close)
    const suffix = authority.slice(close + 1)
    if (suffix && (!suffix.startsWith(':') || !isValidPort(suffix.slice(1)))) return false
    return isValidIpv6(host)
  }
  if (authority.includes('[') || authority.includes(']')) return false
  const parts = authority.split(':')
  if (parts.length > 2) return false
  const host = parts[0]
  if (parts.length === 2 && !isValidPort(parts[1])) return false
  return isValidIpv4(host) || isValidHostname(host)
}

function isAvatarPair(artifactId: unknown, avatarUrl: unknown): boolean {
  if (artifactId === null) return avatarUrl === null
  return isHex32(artifactId) && avatarUrl === expectedArtifactRawUrl(artifactId)
}

export function isProfileSummary(value: unknown): value is TimelineProfileSummary {
  return (
    isPlainObject(value)
    && isHandle(value.handle)
    && isBoundedString(value.display_name, 1, MAX_DISPLAY_NAME_LEN)
    && isAvatarPair(value.avatar_artifact_id, value.avatar_url)
  )
}

export function isProfile(value: unknown): value is TimelineProfile {
  if (!isPlainObject(value) || !isProfileSummary(value)) return false
  const record: Record<string, unknown> = value
  return (
    isBoundedString(record.bio, 0, MAX_BIO_LEN)
    && typeof record.version === 'number'
    && Number.isSafeInteger(record.version)
    && record.version >= 1
    && isTimestamp(record.created_at)
    && isTimestamp(record.updated_at)
  )
}

export function isProfileList(value: unknown): value is TimelineProfileList {
  return (
    isPlainObject(value)
    && Array.isArray(value.profiles)
    && value.profiles.length <= MAX_PROFILES
    && value.profiles.every(isProfile)
  )
}

export function isPostMedia(value: unknown): value is TimelinePostMedia {
  return (
    isPlainObject(value)
    && isHex32(value.artifact_id)
    && isBoundedString(value.alt, 1, MAX_ALT_LEN)
    && value.alt.trim().length > 0
    && value.raw_url === expectedArtifactRawUrl(value.artifact_id)
  )
}

function hasUniqueMediaIds(media: readonly TimelinePostMedia[]): boolean {
  const seen = new Set<string>()
  for (const item of media) {
    if (seen.has(item.artifact_id)) return false
    seen.add(item.artifact_id)
  }
  return true
}

export function profileInitial(profile: Pick<TimelineProfileSummary, 'display_name' | 'handle'>): string {
  const source = profile.display_name.trim() || profile.handle.trim()
  const first = Array.from(source)[0]
  return first ? first.toUpperCase() : '?'
}

export function isReplySummary(value: unknown): value is TimelineReplySummary {
  return (
    isPlainObject(value)
    && isHex32(value.id)
    && isProfileSummary(value.profile)
    && isBoundedString(value.body, 1, MAX_BODY_LEN)
    && isTimestamp(value.created_at)
  )
}

export function isPost(value: unknown): value is TimelinePost {
  return (
    isPlainObject(value)
    && isHex32(value.id)
    && isProfileSummary(value.profile)
    && isBoundedString(value.body, 1, MAX_BODY_LEN)
    && Array.isArray(value.links)
    && value.links.length <= MAX_LINKS
    && value.links.every(isSafeHttpUrl)
    && Array.isArray(value.media)
    && value.media.length <= MAX_MEDIA
    && value.media.every(isPostMedia)
    && hasUniqueMediaIds(value.media)
    && (value.reply_to === null || isReplySummary(value.reply_to))
    && isTimestamp(value.created_at)
  )
}

export function isPostPage(value: unknown): value is TimelinePostPage {
  return (
    isPlainObject(value)
    && Array.isArray(value.posts)
    && value.posts.length <= MAX_POST_LIMIT
    && value.posts.every(isPost)
    && (value.next_cursor === null || isCursor(value.next_cursor))
  )
}

export function isPostDetail(value: unknown): value is TimelinePostDetail {
  return (
    isPlainObject(value)
    && isPost(value.post)
    && (value.parent === null || isPost(value.parent))
    && Array.isArray(value.replies)
    && value.replies.length <= MAX_REPLIES
    && value.replies.every(isPost)
    && typeof value.reply_count === 'number'
    && Number.isSafeInteger(value.reply_count)
    && value.reply_count >= value.replies.length
  )
}

export function profilesApiUrl(): string {
  return `${TIMELINE_API}/profiles`
}

export function profileApiUrl(handle: string): string {
  return `${TIMELINE_API}/profiles/${encodeURIComponent(handle)}`
}

export function postsApiUrl(options: { before?: string | null; limit?: number; profile?: string | null } = {}): string {
  const params = new URLSearchParams()
  if (options.before) params.set('before', options.before)
  if (options.limit !== undefined) {
    if (!Number.isInteger(options.limit) || options.limit < 1 || options.limit > MAX_POST_LIMIT) {
      throw new RangeError(`limit must be an integer between 1 and ${MAX_POST_LIMIT}`)
    }
    params.set('limit', String(options.limit))
  }
  if (options.profile) params.set('profile', options.profile)
  const query = params.toString()
  return query ? `${TIMELINE_API}/posts?${query}` : `${TIMELINE_API}/posts`
}

export function postApiUrl(id: string): string {
  return `${TIMELINE_API}/posts/${encodeURIComponent(id)}`
}

export function timelineProfileHref(handle: string): string {
  return `${TIMELINE_BASE}/profile/${encodeURIComponent(handle)}`
}

export function timelinePostHref(id: string): string {
  return `${TIMELINE_BASE}/post/${encodeURIComponent(id)}`
}

export function timelineFeedHref(options: { profile?: string | null; before?: string | null } = {}): string {
  const base = options.profile ? timelineProfileHref(options.profile) : TIMELINE_BASE
  if (!options.before) return base
  return `${base}?${new URLSearchParams({ before: options.before })}`
}

export function formatLinkLabel(url: string): string {
  const withoutScheme = url.replace(/^https?:\/\//i, '')
  const slashIndex = withoutScheme.indexOf('/')
  if (slashIndex === withoutScheme.length - 1) return withoutScheme.slice(0, -1)
  return withoutScheme
}

const shortMonthDay = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric' })
const shortMonthDayYear = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', year: 'numeric' })

export function formatCompactTime(iso: string, nowMs: number): string {
  const atMs = Date.parse(iso)
  if (!Number.isFinite(atMs)) return iso
  const ageSeconds = (nowMs - atMs) / 1000
  if (ageSeconds < 60) return 'now'
  if (ageSeconds < 3600) return `${Math.floor(ageSeconds / 60)}m`
  if (ageSeconds < 86400) return `${Math.floor(ageSeconds / 3600)}h`
  const at = new Date(atMs)
  const now = new Date(nowMs)
  const formatted = (at.getFullYear() === now.getFullYear() ? shortMonthDay : shortMonthDayYear).format(at)
  return formatted.toLowerCase()
}

export type MergedPosts = {
  posts: TimelinePost[]
  nextCursor: string | null
  addedCount: number
  firstAddedId: string | null
}

// Merge ordered post pages newest-first, keeping the first occurrence of every post id.
export function mergePostPages(pages: readonly TimelinePostPage[]): { posts: TimelinePost[]; nextCursor: string | null } {
  const seen = new Set<string>()
  const posts: TimelinePost[] = []
  for (const page of pages) {
    for (const post of page.posts) {
      if (seen.has(post.id)) continue
      seen.add(post.id)
      posts.push(post)
    }
  }
  return {
    posts,
    nextCursor: pages.length > 0 ? pages[pages.length - 1].next_cursor : null,
  }
}

// Append one older page onto already-rendered posts, reporting only genuinely new rows for focus and status.
export function appendPostPage(existingPosts: readonly TimelinePost[], nextPage: TimelinePostPage): MergedPosts {
  const seen = new Set(existingPosts.map((post) => post.id))
  const added: TimelinePost[] = []
  for (const post of nextPage.posts) {
    if (seen.has(post.id)) continue
    seen.add(post.id)
    added.push(post)
  }
  return {
    posts: [...existingPosts, ...added],
    nextCursor: nextPage.next_cursor,
    addedCount: added.length,
    firstAddedId: added[0]?.id ?? null,
  }
}

const NOT_FOUND_MESSAGES = new Map<string, string>([
  ['profile_not_found', 'profile not found'],
  ['post_not_found', 'post not found'],
])

const INVALID_MESSAGES = new Map<string, string>([
  ['invalid_handle', 'invalid profile handle'],
  ['invalid_post_id', 'invalid post id'],
  ['invalid_cursor', 'invalid cursor'],
])

async function readErrorMeta(response: Response): Promise<{ code?: string }> {
  try {
    const body: unknown = await response.json()
    if (isPlainObject(body) && typeof body.code === 'string') return { code: body.code }
  } catch {
    // Non-JSON error bodies from gateways or proxies still map cleanly by HTTP status.
  }
  return {}
}

async function fetchResponse(url: string, fallbackMessage: string, signal?: AbortSignal): Promise<Response> {
  try {
    return await fetch(url, { signal, cache: 'no-store' })
  } catch (cause) {
    if (isAbortError(cause)) throw cause
    throw new TimelineApiError('unavailable', fallbackMessage, { retryable: true, cause })
  }
}

async function classifyHttpError(
  response: Response,
  fallbackMessage: string,
  notFoundFallback?: string,
): Promise<TimelineApiError> {
  const { code } = await readErrorMeta(response)
  if (response.status === 404) {
    const message = NOT_FOUND_MESSAGES.get(code ?? '') ?? notFoundFallback ?? fallbackMessage
    return new TimelineApiError('not_found', message, {
      status: response.status,
      code: code ?? 'not_found',
      retryable: false,
    })
  }
  if (response.status === 422) {
    const message = INVALID_MESSAGES.get(code ?? '') ?? fallbackMessage
    return new TimelineApiError('invalid', message, {
      status: response.status,
      code: code ?? 'invalid_request',
      retryable: false,
    })
  }
  return new TimelineApiError('unavailable', fallbackMessage, {
    status: response.status,
    code: code ?? `http_${response.status}`,
    retryable: true,
  })
}

async function decodeValidatedJson<T>(
  response: Response,
  validator: (value: unknown) => value is T,
  fallbackMessage: string,
): Promise<T> {
  try {
    return await readJson<T>(response, validator)
  } catch (cause) {
    if (isAbortError(cause)) throw cause
    throw new TimelineApiError('unexpected', fallbackMessage, {
      status: response.status,
      code: 'unexpected_response',
      retryable: true,
      cause,
    })
  }
}

async function fetchValidated<T>(
  url: string,
  validator: (value: unknown) => value is T,
  fallbackMessage: string,
  signal?: AbortSignal,
  notFoundFallback?: string,
): Promise<T> {
  const response = await fetchResponse(url, fallbackMessage, signal)
  if (!response.ok) throw await classifyHttpError(response, fallbackMessage, notFoundFallback)
  return decodeValidatedJson(response, validator, fallbackMessage)
}

export async function listProfiles(signal?: AbortSignal): Promise<TimelineProfileList> {
  return fetchValidated(profilesApiUrl(), isProfileList, 'could not load profiles', signal)
}

export async function getProfile(handle: string, signal?: AbortSignal): Promise<TimelineProfile> {
  if (!isHandle(handle)) {
    throw new TimelineApiError('invalid', 'invalid profile handle', {
      status: 422,
      code: 'invalid_handle',
      retryable: false,
    })
  }
  return fetchValidated(profileApiUrl(handle), isProfile, 'could not load profile', signal, 'profile not found')
}

export async function listPosts(
  options: { before?: string | null; limit?: number; profile?: string | null } = {},
  signal?: AbortSignal,
): Promise<TimelinePostPage> {
  if (options.profile && !isHandle(options.profile)) {
    throw new TimelineApiError('invalid', 'invalid profile handle', {
      status: 422,
      code: 'invalid_handle',
      retryable: false,
    })
  }
  const message = options.before
    ? 'could not load older posts'
    : options.profile
      ? 'could not load posts'
      : 'could not load timeline'
  return fetchValidated(
    postsApiUrl(options),
    isPostPage,
    message,
    signal,
    options.profile ? 'profile not found' : undefined,
  )
}

export async function getPostDetail(id: string, signal?: AbortSignal): Promise<TimelinePostDetail> {
  if (!isHex32(id)) {
    throw new TimelineApiError('invalid', 'invalid post id', {
      status: 422,
      code: 'invalid_post_id',
      retryable: false,
    })
  }
  return fetchValidated(postApiUrl(id), isPostDetail, 'could not load post', signal, 'post not found')
}

export function profilesQueryOptions() {
  return queryOptions({
    queryKey: ['timeline', 'profiles'] as const,
    staleTime: 15_000,
    retry: false,
    queryFn: ({ signal }) => listProfiles(signal),
  })
}

export function profileQueryOptions(handle: string) {
  return queryOptions({
    queryKey: ['timeline', 'profile', handle] as const,
    staleTime: 15_000,
    retry: false,
    queryFn: ({ signal }) => getProfile(handle, signal),
  })
}

export function postsInfiniteQueryOptions(options: { profile?: string | null; before?: string | null }) {
  const profile = options.profile || null
  const before = options.before || null
  return infiniteQueryOptions({
    queryKey: ['timeline', 'posts', profile ?? '', before ?? ''] as const,
    staleTime: 15_000,
    retry: false,
    initialPageParam: before as string | null,
    getNextPageParam: (lastPage: TimelinePostPage) => lastPage.next_cursor ?? undefined,
    queryFn: ({ pageParam, signal }) => listPosts({ profile, before: pageParam }, signal),
  })
}

export function postDetailQueryOptions(id: string) {
  return queryOptions({
    queryKey: ['timeline', 'post', id] as const,
    staleTime: 15_000,
    retry: false,
    queryFn: ({ signal }) => getPostDetail(id, signal),
  })
}
