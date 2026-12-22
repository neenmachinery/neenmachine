import { type ReactNode, useState } from 'react'
import { Link } from 'react-router'
import { Time } from '../Time'
import { buttonStyle, Glyph as FileGlyph, Icon, metaStyle, readingStyle, StatusBadge } from '../ui'
import { clock as durationClock, exactKeys, pageKinds as pageSummaryKinds, pageLink, plainObject, type PageKind, type PageSeries } from './pagesApi'

type EventIdentity = { source: string; kind: string }
export type PageBoardSubject = 'page' | 'board'
export type PageBoardReply = 'loading' | 'failed' | {
  event: unknown
  detail: unknown
  error: string | null
  status?: number
}

const pageKinds = new Set(['page_published', 'page_updated', 'page_restored', 'page_noted'])
const boardTones: ReadonlyMap<string, string> = new Map([
  ['board_created', 'text-positive'],
  ['board_renamed', 'text-muted'],
  ['board_updated', 'text-muted'],
  ['board_trashed', 'text-danger'],
  ['board_restored', 'text-positive'],
])

export const boardKindTone = (kind: string) => boardTones.get(kind)

export function pageBoardSubject(event?: EventIdentity | null): PageBoardSubject | null {
  if (event?.source !== 'neenmachine') return null
  if (pageKinds.has(event.kind)) return 'page'
  if (boardTones.has(event.kind)) return 'board'
  return null
}

const utf8Encoder = new TextEncoder()
const MAX_INT32 = 2_147_483_647
const MAX_URL_BYTES = 2048
const MAX_METADATA_BYTES = 20_480
const hex32Pattern = /^[0-9a-f]{32}$/
const tagPattern = /^[a-z0-9][a-z0-9-]{0,31}$/
const seriesSlugPattern = /^[a-z0-9][a-z0-9-]{0,63}$/
const httpUrlPattern = /^https?:\/\/\S+$/
const isoZonePattern = /(?:Z|[+-]\d{2}:\d{2})$/i
const disallowedUnicodePattern = /[\p{Cc}\p{Cf}]/u
const disallowedNoteUnicodePattern = /\p{Cf}|(?![\n\t])\p{Cc}/u

const utf8Bytes = (value: string) => utf8Encoder.encode(value).length

function scalarLength(value: string) {
  let count = 0
  for (let i = 0; i < value.length; i++) {
    const code = value.charCodeAt(i)
    if (code >= 0xd800 && code <= 0xdbff) {
      const next = value.charCodeAt(i + 1)
      if (next >= 0xdc00 && next <= 0xdfff) i++
    }
    count++
  }
  return count
}

function hasLoneSurrogate(value: string) {
  for (let i = 0; i < value.length; i++) {
    const code = value.charCodeAt(i)
    if (code >= 0xd800 && code <= 0xdbff) {
      const next = value.charCodeAt(i + 1)
      if (next >= 0xdc00 && next <= 0xdfff) i++
      else return true
    } else if (code >= 0xdc00 && code <= 0xdfff) {
      return true
    }
  }
  return false
}

const hasDisallowedUnicode = (value: string) => hasLoneSurrogate(value) || disallowedUnicodePattern.test(value)
const isHex32 = (value: unknown): value is string => typeof value === 'string' && hex32Pattern.test(value)
const isIntRange = (value: unknown, min: number, max: number): value is number =>
  typeof value === 'number' && Number.isSafeInteger(value) && value >= min && value <= max

function isBoundedText(value: unknown, maxChars: number, maxBytes?: number, trimmed = false): value is string {
  if (typeof value !== 'string') return false
  const chars = scalarLength(value)
  if (chars < 1 || chars > maxChars || !value.trim() || (trimmed && value !== value.trim()) || hasDisallowedUnicode(value)) return false
  return maxBytes === undefined || utf8Bytes(value) <= maxBytes
}

function isIsoTimestamp(value: unknown): value is string {
  return typeof value === 'string' && scalarLength(value) >= 1 && scalarLength(value) <= 40 &&
    !hasDisallowedUnicode(value) && isoZonePattern.test(value) && Number.isFinite(Date.parse(value))
}

function isNoteBody(value: unknown): value is string {
  if (typeof value !== 'string') return false
  const chars = scalarLength(value)
  return chars >= 1 && chars <= 4000 && value.trim().length > 0 && value === value.trim() &&
    !hasLoneSurrogate(value) && !disallowedNoteUnicodePattern.test(value)
}

function isBoardSummaryText(value: unknown): value is string {
  if (typeof value !== 'string') return false
  const chars = scalarLength(value)
  return chars >= 1 && chars <= 500 && value.trim().length > 0 &&
    !hasLoneSurrogate(value) && utf8Bytes(value) <= 2000
}

function isHttpUrl(value: string) {
  if (!httpUrlPattern.test(value)) return false
  try {
    const parsed = new URL(value)
    return (parsed.protocol === 'https:' || parsed.protocol === 'http:') && !parsed.username && !parsed.password
  } catch { return false }
}

function isPageUrl(value: unknown, id: string): value is string {
  return typeof value === 'string' && scalarLength(value) >= 1 && scalarLength(value) <= MAX_URL_BYTES &&
    !hasDisallowedUnicode(value) && utf8Bytes(value) <= MAX_URL_BYTES && isHttpUrl(value) && value.endsWith(`/p/${id}/`)
}

function isCoverUrl(value: unknown): value is string | null {
  if (value === null) return true
  if (typeof value !== 'string' || !value || hasDisallowedUnicode(value) || /\s/.test(value) ||
    utf8Bytes(value) > MAX_URL_BYTES) return false
  return (value.startsWith('/') && !value.startsWith('//')) || isHttpUrl(value)
}

function isCanonicalMetadataWithinLimit(metadata: Record<string, unknown>) {
  const ordered = Object.fromEntries(Object.keys(metadata).sort().map(key => [key, metadata[key]]))
  return utf8Bytes(JSON.stringify(ordered)) <= MAX_METADATA_BYTES
}

export type PageContextSummary = {
  id: string; title: string; subtitle: string | null; kind: PageKind | null; cover_url: string | null
  tags: string[]; duration_sec: number | null; reading_time_min: number | null; author: string | null
  series: PageSeries | null; version: number; updated_at: string; url: string
}
export type PageContextChange =
  | { type: 'published'; version: number; object_title: string }
  | { type: 'updated'; version: number; object_title: string }
  | { type: 'restored'; version: number; restored_from: number; object_title: string }
  | { type: 'noted'; version: number; object_title: string; note_id: number; body: string; live: boolean; resolved: boolean | null }
export type PageContext =
  | { type: 'neenmachine_page_live'; page: PageContextSummary; change: PageContextChange }
  | { type: 'neenmachine_page_revoked'; page: null; change: PageContextChange }

export type BoardContextSummary = {
  id: string; title: string; revision: number; updated_at: string; url: string; render_url: string | null
}
export type BoardContextChange =
  | { type: 'created'; revision: number; object_title: string }
  | { type: 'renamed'; revision: number; object_title: string }
  | { type: 'updated'; revision: number; operation_id: string; object_title: string; change_summary: string }
  | { type: 'trashed'; revision: number; object_title: string }
  | { type: 'restored'; revision: number; object_title: string }
export type BoardContext =
  | { type: 'neenmachine_board_live'; board: BoardContextSummary & { render_url: string }; change: BoardContextChange }
  | { type: 'neenmachine_board_trashed'; board: BoardContextSummary & { render_url: null }; change: BoardContextChange }
  | { type: 'neenmachine_board_purged'; board: null; change: BoardContextChange }

export type PageBoardContext = PageContext | BoardContext

const pageSummaryKeys = ['id', 'title', 'subtitle', 'kind', 'cover_url', 'tags', 'duration_sec', 'reading_time_min', 'author', 'series', 'version', 'updated_at', 'url']
const boardSummaryKeys = ['id', 'title', 'revision', 'updated_at', 'url', 'render_url']
const boardChangeTypes: Record<string, Exclude<BoardContextChange['type'], 'updated'>> = {
  board_created: 'created',
  board_renamed: 'renamed',
  board_trashed: 'trashed',
  board_restored: 'restored',
}

function isPageSeries(value: unknown): value is PageSeries | null {
  if (value === null) return true
  return plainObject(value) && exactKeys(value, ['slug', 'title', 'position']) &&
    typeof value.slug === 'string' && seriesSlugPattern.test(value.slug) &&
    isBoundedText(value.title, 200) && isIntRange(value.position, 1, 999)
}

function isPageSummary(value: unknown): value is PageContextSummary {
  return plainObject(value) && exactKeys(value, pageSummaryKeys) &&
    isHex32(value.id) && isBoundedText(value.title, 200) &&
    (value.subtitle === null || isBoundedText(value.subtitle, 300)) &&
    (value.kind === null || (typeof value.kind === 'string' && (pageSummaryKinds as readonly string[]).includes(value.kind))) &&
    isCoverUrl(value.cover_url) &&
    Array.isArray(value.tags) && value.tags.length <= 12 &&
    value.tags.every(tag => typeof tag === 'string' && tagPattern.test(tag)) &&
    new Set(value.tags).size === value.tags.length &&
    (value.duration_sec === null || isIntRange(value.duration_sec, 0, 86_400)) &&
    (value.reading_time_min === null || isIntRange(value.reading_time_min, 0, 600)) &&
    (value.author === null || isBoundedText(value.author, 100)) &&
    isPageSeries(value.series) && isIntRange(value.version, 1, MAX_INT32) &&
    isIsoTimestamp(value.updated_at) && isPageUrl(value.url, value.id)
}

function isPageNotedChange(value: Record<string, unknown>, revoked: boolean): boolean {
  if (!exactKeys(value, ['type', 'version', 'object_title', 'note_id', 'body', 'live', 'resolved'])) return false
  if (value.type !== 'noted' || !isIntRange(value.version, 1, MAX_INT32)) return false
  if (!isBoundedText(value.object_title, 200, undefined, true) || !isIntRange(value.note_id, 1, Number.MAX_SAFE_INTEGER)) return false
  if (!isNoteBody(value.body) || typeof value.live !== 'boolean') return false
  if (revoked && value.live) return false
  if (value.live ? typeof value.resolved !== 'boolean' : value.resolved !== null) return false
  return isCanonicalMetadataWithinLimit({ version: value.version, note_id: value.note_id, object_title: value.object_title, body: value.body })
}

function isPageChange(value: unknown, kind: string, revoked: boolean): value is PageContextChange {
  if (!plainObject(value)) return false
  switch (kind) {
    case 'page_published':
    case 'page_updated':
      return exactKeys(value, ['type', 'version', 'object_title']) &&
        value.type === (kind === 'page_published' ? 'published' : 'updated') &&
        isIntRange(value.version, 1, MAX_INT32) &&
        isBoundedText(value.object_title, 200, undefined, true) &&
        isCanonicalMetadataWithinLimit({ version: value.version, object_title: value.object_title })
    case 'page_restored':
      return exactKeys(value, ['type', 'version', 'restored_from', 'object_title']) &&
        value.type === 'restored' && isIntRange(value.version, 1, MAX_INT32) &&
        isIntRange(value.restored_from, 1, MAX_INT32) && isBoundedText(value.object_title, 200, undefined, true) &&
        isCanonicalMetadataWithinLimit({ version: value.version, restored_from: value.restored_from, object_title: value.object_title })
    case 'page_noted':
      return isPageNotedChange(value, revoked)
    default:
      return false
  }
}

export function isPageContext(value: unknown, event: EventIdentity | null): value is PageContext {
  if (!plainObject(value) || !exactKeys(value, ['type', 'page', 'change'])) return false
  if (event?.source !== 'neenmachine' || !pageKinds.has(event.kind)) return false
  if (value.type === 'neenmachine_page_live') return isPageSummary(value.page) && isPageChange(value.change, event.kind, false)
  if (value.type === 'neenmachine_page_revoked') return value.page === null && isPageChange(value.change, event.kind, true)
  return false
}

function isBoardSummary(value: unknown, trashed: boolean): value is BoardContextSummary {
  if (!plainObject(value) || !exactKeys(value, boardSummaryKeys)) return false
  if (!isHex32(value.id) || !isBoundedText(value.title, 200, 800) ||
    !isIntRange(value.revision, 0, Number.MAX_SAFE_INTEGER) || !isIsoTimestamp(value.updated_at)) return false
  if (trashed) return value.url === '/board/trash' && value.render_url === null
  const expectedUrl = `/board/${value.id}`
  const expectedRender = `/board/api/boards/${value.id}/render.png?revision=${value.revision}`
  return value.url === expectedUrl && value.render_url === expectedRender &&
    utf8Bytes(value.url) <= MAX_URL_BYTES && utf8Bytes(value.render_url) <= MAX_URL_BYTES
}

function isBoardChange(value: unknown, kind: string): value is BoardContextChange {
  if (!plainObject(value)) return false
  if (kind === 'board_updated') {
    return exactKeys(value, ['type', 'revision', 'operation_id', 'object_title', 'change_summary']) &&
      value.type === 'updated' && isIntRange(value.revision, 0, Number.MAX_SAFE_INTEGER) &&
      isHex32(value.operation_id) && isBoundedText(value.object_title, 200, 800) &&
      isBoardSummaryText(value.change_summary) &&
      isCanonicalMetadataWithinLimit({
        revision: value.revision, operation_id: value.operation_id,
        object_title: value.object_title, change_summary: value.change_summary,
      })
  }
  const expected = Object.hasOwn(boardChangeTypes, kind) ? boardChangeTypes[kind] : undefined
  if (!expected) return false
  return exactKeys(value, ['type', 'revision', 'object_title']) &&
    value.type === expected &&
    (kind === 'board_created' ? value.revision === 0 : isIntRange(value.revision, 0, Number.MAX_SAFE_INTEGER)) &&
    isBoundedText(value.object_title, 200, 800) &&
    isCanonicalMetadataWithinLimit({ revision: value.revision, object_title: value.object_title })
}

export function isBoardContext(value: unknown, event: EventIdentity | null): value is BoardContext {
  if (!plainObject(value) || !exactKeys(value, ['type', 'board', 'change'])) return false
  if (event?.source !== 'neenmachine' || !boardTones.has(event.kind)) return false
  if (value.type === 'neenmachine_board_live') return isBoardSummary(value.board, false) && isBoardChange(value.change, event.kind)
  if (value.type === 'neenmachine_board_trashed') return isBoardSummary(value.board, true) && isBoardChange(value.change, event.kind)
  if (value.type === 'neenmachine_board_purged') return value.board === null && isBoardChange(value.change, event.kind)
  return false
}

function detailType(detail: unknown): unknown {
  return detail && typeof detail === 'object' ? (detail as { type?: unknown }).type : undefined
}

function isPageDetailType(detail: unknown): detail is PageContext {
  const type = detailType(detail)
  return type === 'neenmachine_page_live' || type === 'neenmachine_page_revoked'
}

function isBoardDetailType(detail: unknown): detail is BoardContext {
  const type = detailType(detail)
  return type === 'neenmachine_board_live' || type === 'neenmachine_board_trashed' || type === 'neenmachine_board_purged'
}

export function assertPageBoardContext(detail: unknown, event: EventIdentity | null, ok: boolean): void {
  const subject = pageBoardSubject(event)
  if ((isPageDetailType(detail) || (ok && subject === 'page')) && !isPageContext(detail, event)) {
    throw new Error('unexpected page context')
  }
  if ((isBoardDetailType(detail) || (ok && subject === 'board')) && !isBoardContext(detail, event)) {
    throw new Error('unexpected board context')
  }
}

export function hasPageBoardHeading(reply: PageBoardReply): boolean {
  if (typeof reply !== 'object') return false
  const type = detailType(reply.detail)
  return type === 'neenmachine_page_live' || type === 'neenmachine_board_live' || type === 'neenmachine_board_trashed'
}

const actionLinkStyle = `${buttonStyle} button min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse max-[700px]:min-h-target-coarse max-[700px]:min-w-target-coarse`

function PreviewImage({ src, alt, fit }: { src: string | null; alt: string; fit: 'cover' | 'contain' }) {
  const [failed, setFailed] = useState(false)
  if (!src || failed) {
    return <p className="m-0 mt-5 border border-line-strong bg-stripe px-4 py-3 font-mono text-2xs text-muted">preview unavailable</p>
  }
  return <figure className="m-0 mt-5 border border-line-strong bg-stripe">
    <img
      className={fit === 'cover' ? 'block aspect-video w-full max-w-full object-cover' : 'block h-auto max-h-[26rem] w-full max-w-full object-contain'}
      src={src}
      alt={alt}
      width={1600}
      height={900}
      loading="lazy"
      decoding="async"
      onError={() => setFailed(true)}
    />
  </figure>
}

function pageLength(page: Pick<PageContextSummary, 'duration_sec' | 'reading_time_min'>) {
  if (page.duration_sec !== null) return durationClock(page.duration_sec)
  return page.reading_time_min === null ? null : `${page.reading_time_min} min read`
}

function PageChangeSection({ change }: { change: PageContextChange }) {
  return <section className="mt-6 border border-line-strong bg-selected px-4 py-3 [&>:last-child]:mb-0">
    <h3 className="mx-0 mt-0 mb-1.5 font-mono text-2xs text-muted">event change</h3>
    {change.type === 'published' && <p className="m-0">published version {change.version} · {change.object_title}</p>}
    {change.type === 'updated' && <p className="m-0">updated to version {change.version} · {change.object_title}</p>}
    {change.type === 'restored' && <p className="m-0">restored version {change.version} from version {change.restored_from} · {change.object_title}</p>}
    {change.type === 'noted' && <>
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1 font-mono text-2xs text-muted">
        <StatusBadge tone={change.live && change.resolved ? 'good' : 'neutral'}>
          {!change.live ? 'note deleted' : change.resolved ? 'resolved' : 'open'}
        </StatusBadge>
        <span>version {change.version}</span>
        <span className="min-w-0 wrap-anywhere">{change.object_title}</span>
      </div>
      <p className={`${readingStyle} mt-2 mb-0 whitespace-pre-wrap wrap-anywhere`}>{change.body}</p>
    </>}
  </section>
}

function PageContextView({ detail }: { detail: PageContext }) {
  if (detail.type === 'neenmachine_page_revoked') {
    return <div className="mt-6 wrap-anywhere">
      <section>
        <h3 className="mx-0 mt-0 mb-2 text-[1rem]">page unavailable</h3>
        <p className="m-0 text-muted">this page is no longer available.</p>
      </section>
      <PageChangeSection change={detail.change} />
    </div>
  }
  const { page, change } = detail
  const lengthText = pageLength(page)
  return <div className="mt-6 wrap-anywhere">
    <p className="mx-0 mt-0 mb-[8px] flex flex-wrap items-center gap-[8px] font-mono text-2xs font-medium text-muted">
      <FileGlyph name={page.kind ?? 'file'} />
      <span>current page</span>
      {page.kind && <span>{page.kind}</span>}
      <span>v{page.version}</span>
    </p>
    <h2>{page.title}</h2>
    {page.subtitle && <p className="mt-1 mb-0 text-sm text-muted wrap-anywhere">{page.subtitle}</p>}
    <p className={`${metaStyle} mt-1.5 mb-0 mx-0 font-mono text-2xs`}>
      {page.author && <span>{page.author}</span>}
      {lengthText && <span>{lengthText}</span>}
      {page.series && <span>{page.series.title} · #{page.series.position}</span>}
      <span>updated <Time iso={page.updated_at} /></span>
    </p>
    {page.tags.length > 0 && <div className="mt-2 flex flex-wrap gap-1">
      {page.tags.map(tag => <StatusBadge key={tag}>{tag}</StatusBadge>)}
    </div>}
    <p><Link data-primitive="" data-ui="button" className={actionLinkStyle} to={pageLink(page.id)}>open page</Link></p>
    <PageChangeSection change={change} />
    <PreviewImage key={page.cover_url ?? 'none'} src={page.cover_url} alt={`cover preview for ${page.title}`} fit="cover" />
  </div>
}

function BoardChangeSection({ change }: { change: BoardContextChange }) {
  return <section className="mt-6 border border-line-strong bg-selected px-4 py-3 [&>:last-child]:mb-0">
    <h3 className="mx-0 mt-0 mb-1.5 font-mono text-2xs text-muted">event change</h3>
    {change.type === 'created' && <p className="m-0">created {change.object_title} · revision {change.revision}</p>}
    {change.type === 'renamed' && <p className="m-0">renamed to {change.object_title} · revision {change.revision}</p>}
    {change.type === 'trashed' && <p className="m-0">moved {change.object_title} to trash · revision {change.revision}</p>}
    {change.type === 'restored' && <p className="m-0">restored {change.object_title} · revision {change.revision}</p>}
    {change.type === 'updated' && <>
      <p className={`${metaStyle} m-0 font-mono text-2xs`}>
        <span>revision {change.revision}</span>
        <span>{change.object_title}</span>
      </p>
      <p className={`${readingStyle} mt-2 mb-0 whitespace-pre-wrap wrap-anywhere`}>{change.change_summary}</p>
    </>}
  </section>
}

function BoardContextView({ detail }: { detail: BoardContext }) {
  if (detail.type === 'neenmachine_board_purged') {
    return <div className="mt-6 wrap-anywhere">
      <section>
        <h3 className="mx-0 mt-0 mb-2 text-[1rem]">board unavailable</h3>
        <p className="m-0 text-muted">this board was permanently deleted.</p>
      </section>
      <BoardChangeSection change={detail.change} />
    </div>
  }
  const { board, change } = detail
  const trashed = detail.type === 'neenmachine_board_trashed'
  return <div className="mt-6 wrap-anywhere">
    <p className="mx-0 mt-0 mb-[8px] flex flex-wrap items-center gap-[8px] font-mono text-2xs font-medium text-muted">
      <Icon name="board" />
      <span>{trashed ? 'trashed board' : 'current board'}</span>
    </p>
    <h2>{board.title}</h2>
    <div className="mt-1.5 flex flex-wrap items-center gap-x-2 gap-y-1 font-mono text-2xs text-muted">
      {trashed && <StatusBadge tone="warn">in trash</StatusBadge>}
      <StatusBadge>revision {board.revision}</StatusBadge>
      <span>updated <Time iso={board.updated_at} /></span>
    </div>
    <p><Link data-primitive="" data-ui="button" className={actionLinkStyle} to={board.url}>{trashed ? 'open board trash' : 'open board'}</Link></p>
    <BoardChangeSection change={change} />
    {!trashed && <PreviewImage key={board.render_url} src={board.render_url} alt={`board preview for ${board.title} at revision ${board.revision}`} fit="contain" />}
  </div>
}

function PageBoardError({ subject, reply, retry }: { subject: PageBoardSubject; reply: PageBoardReply; retry: ReactNode }) {
  if (typeof reply === 'object' && reply.status === 404) {
    if (!reply.event) return <p className="text-muted">activity event not found.</p>
    return <div>
      <h3 className="mx-0 mt-7 mb-2 text-[1rem]">{subject} event unavailable</h3>
      <p className="text-muted">this {subject} event is no longer available.</p>
    </div>
  }
  if (typeof reply === 'object' && reply.status === 410) {
    return <div>
      <h3 className="mx-0 mt-7 mb-2 text-[1rem]">{subject} unavailable</h3>
      <p className="text-muted">this {subject} is no longer available.</p>
    </div>
  }
  return <p role="alert">could not load the {subject} context. {retry}</p>
}

export function PageBoardDetail({ subject, reply, retry }: { subject: PageBoardSubject; reply: PageBoardReply; retry: ReactNode }) {
  if (reply === 'loading') return <p className="text-muted" role="status">loading {subject} context…</p>
  if (typeof reply === 'object' && reply.status === 413) return <p role="alert">content is too large to display safely.</p>
  if (reply === 'failed' || reply.error) return <PageBoardError subject={subject} reply={reply} retry={retry} />
  if (isPageDetailType(reply.detail)) return <PageContextView detail={reply.detail} />
  if (isBoardDetailType(reply.detail)) return <BoardContextView detail={reply.detail} />
  return <p className="text-muted">no details for this event.</p>
}
