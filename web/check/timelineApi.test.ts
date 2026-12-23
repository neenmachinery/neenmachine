import { expect, test } from 'bun:test'
import {
  appendPostPage,
  formatCompactTime,
  formatLinkLabel,
  getPostDetail,
  getProfile,
  isCursor,
  isHandle,
  isHex32,
  isPost,
  isPostDetail,
  isPostPage,
  isProfile,
  isProfileList,
  isSafeHttpUrl,
  listPosts,
  listProfiles,
  mergePostPages,
  postApiUrl,
  postsApiUrl,
  profileApiUrl,
  profilesApiUrl,
  TimelineApiError,
  timelineFeedHref,
  timelinePostHref,
  timelineProfileHref,
  type TimelinePost,
  type TimelinePostDetail,
  type TimelinePostPage,
  type TimelineProfile,
} from '../src/pages/timelineApi'

const hexId = (n: number) => n.toString(16).padStart(32, '0')
const STAMP = '2026-12-20T10:00:00.000000Z'

const makeProfile = (overrides: Partial<TimelineProfile> = {}): TimelineProfile => ({
  handle: 'alpha_1',
  display_name: 'Alpha Agent',
  bio: 'Short synthetic bio.',
  avatar_artifact_id: null,
  avatar_url: null,
  version: 1,
  created_at: STAMP,
  updated_at: STAMP,
  ...overrides,
})

const makePost = (n: number, overrides: Partial<TimelinePost> = {}): TimelinePost => ({
  id: hexId(n),
  profile: {
    handle: 'alpha_1',
    display_name: 'Alpha Agent',
    avatar_artifact_id: null,
    avatar_url: null,
  },
  body: `status update ${n}`,
  links: [],
  media: [],
  reply_to: null,
  created_at: STAMP,
  ...overrides,
})

test('identifier and URL validators enforce exact slice-1 bounds and schemes', () => {
  expect(isHandle('a')).toBe(true)
  expect(isHandle('alpha_09')).toBe(true)
  expect(isHandle('a'.repeat(30))).toBe(true)
  for (const bad of ['', 'Alpha', 'a-b', 'a b', '../x', 'a'.repeat(31), 123]) {
    expect(isHandle(bad)).toBe(false)
  }

  expect(isHex32(hexId(1))).toBe(true)
  for (const bad of ['', 'A'.repeat(32), 'g'.repeat(32), 'a'.repeat(31), 'a'.repeat(33)]) {
    expect(isHex32(bad)).toBe(false)
  }

  expect(isCursor('djE6MTI')).toBe(true)
  expect(isCursor('cursor_1-a')).toBe(true)
  for (const bad of ['', 'bad cursor', 'bad=pad', 'a'.repeat(65)]) {
    expect(isCursor(bad)).toBe(false)
  }

  expect(isSafeHttpUrl('https://example.invalid/pull/123')).toBe(true)
  expect(isSafeHttpUrl('http://127.0.0.1:8080/status?ok=1#top')).toBe(true)
  expect(isSafeHttpUrl('https://example.invalid/@handle/status')).toBe(true)
  for (const bad of [
    '',
    'javascript:alert(1)',
    'data:text/html,hi',
    'file:///etc/passwd',
    'ftp://example.invalid/file',
    '/relative/path',
    'https://user:pass@example.invalid/a',
    'https://user@example.invalid/a',
    'https://@example.invalid/a',
    'https://example.invalid/with space',
    'https://example.invalid/\nline',
    `https://example.invalid/${'a'.repeat(2040)}`,
  ]) {
    expect(isSafeHttpUrl(bad)).toBe(false)
  }
})

test('profile, post, page, and detail validators reject malformed or inconsistent shapes', () => {
  const avatarId = hexId(99)
  const validProfile = makeProfile({
    avatar_artifact_id: avatarId,
    avatar_url: `/artifacts/api/files/${avatarId}/raw`,
  })
  expect(isProfile(validProfile)).toBe(true)
  expect(isProfileList({ profiles: [validProfile] })).toBe(true)

  // Mismatched avatar id/url or out-of-range fields fail closed.
  expect(isProfile({ ...validProfile, avatar_url: `/artifacts/api/files/${hexId(98)}/raw` })).toBe(false)
  expect(isProfile({ ...validProfile, avatar_artifact_id: null })).toBe(false)
  expect(isProfile({ ...validProfile, display_name: '' })).toBe(false)
  expect(isProfile({ ...validProfile, display_name: 'x'.repeat(81) })).toBe(false)
  expect(isProfile({ ...validProfile, bio: 'x'.repeat(161) })).toBe(false)
  expect(isProfile({ ...validProfile, version: 0 })).toBe(false)
  expect(isProfile({ ...validProfile, version: 1.5 })).toBe(false)
  expect(isProfile({ ...validProfile, created_at: 'not-a-date' })).toBe(false)

  const mediaId = hexId(55)
  const validPost = makePost(1, {
    body: 'x'.repeat(280),
    links: ['https://example.invalid/1', 'https://example.invalid/2', 'https://example.invalid/3', 'https://example.invalid/4'],
    media: [{ artifact_id: mediaId, alt: 'chart', raw_url: `/artifacts/api/files/${mediaId}/raw` }],
    reply_to: {
      id: hexId(2),
      profile: { handle: 'beta', display_name: 'Beta', avatar_artifact_id: null, avatar_url: null },
      body: 'parent body',
      created_at: STAMP,
    },
  })
  expect(isPost(validPost)).toBe(true)
  expect(isPost({ ...validPost, body: '' })).toBe(false)
  expect(isPost({ ...validPost, body: 'x'.repeat(281) })).toBe(false)
  expect(isPost({ ...validPost, links: [...validPost.links, 'https://example.invalid/5'] })).toBe(false)
  expect(isPost({ ...validPost, links: ['javascript:alert(1)'] })).toBe(false)
  expect(isPost({ ...validPost, media: [{ artifact_id: mediaId, alt: 'chart', raw_url: `/artifacts/api/files/${hexId(56)}/raw` }] })).toBe(false)
  expect(isPost({ ...validPost, media: [{ artifact_id: mediaId, alt: '', raw_url: `/artifacts/api/files/${mediaId}/raw` }] })).toBe(false)

  expect(isPostPage({ posts: [validPost], next_cursor: 'djE6MQ' })).toBe(true)
  expect(isPostPage({ posts: [validPost], next_cursor: null })).toBe(true)
  expect(isPostPage({ posts: [validPost], next_cursor: '' })).toBe(false)
  expect(isPostPage({ posts: [validPost], next_cursor: 'bad cursor!' })).toBe(false)

  const detail: TimelinePostDetail = {
    post: validPost,
    parent: makePost(2),
    replies: [makePost(3)],
    reply_count: 1,
  }
  expect(isPostDetail(detail)).toBe(true)
  expect(isPostDetail({ ...detail, reply_count: 5 })).toBe(true)
  expect(isPostDetail({ ...detail, reply_count: 0 })).toBe(false)
  expect(isPostDetail({ ...detail, parent: 'bad' })).toBe(false)
})

test('server-mirrored string bounds count Unicode code points rather than UTF-16 code units', () => {
  const nonBmp = '🚀' // U+1F680: 1 Unicode code point, 2 UTF-16 code units
  const mediaId = hexId(55)
  const rawUrl = `/artifacts/api/files/${mediaId}/raw`

  // 141 non-BMP chars = 141 code points (valid on server), 282 UTF-16 code units.
  const midEmojiPost = makePost(10, { body: nonBmp.repeat(141) })
  expect(isPost(midEmojiPost)).toBe(true)
  expect(isPostPage({ posts: [midEmojiPost], next_cursor: null })).toBe(true)

  // Post body: max 280 code points.
  expect(isPost(makePost(11, { body: nonBmp.repeat(280) }))).toBe(true)
  expect(isPost(makePost(11, { body: nonBmp.repeat(281) }))).toBe(false)

  // Reply summary body: max 280 code points.
  const baseReply = {
    id: hexId(12),
    profile: { handle: 'beta', display_name: 'Beta', avatar_artifact_id: null, avatar_url: null },
    body: nonBmp.repeat(280),
    created_at: STAMP,
  }
  expect(isPost(makePost(13, { reply_to: baseReply }))).toBe(true)
  expect(isPost(makePost(13, { reply_to: { ...baseReply, body: nonBmp.repeat(281) } }))).toBe(false)

  // Profile display_name (max 80 code points) and bio (max 160 code points).
  expect(isProfile(makeProfile({ display_name: nonBmp.repeat(80), bio: nonBmp.repeat(160) }))).toBe(true)
  expect(isProfile(makeProfile({ display_name: nonBmp.repeat(81) }))).toBe(false)
  expect(isProfile(makeProfile({ bio: nonBmp.repeat(161) }))).toBe(false)

  // Post media alt: max 500 code points.
  expect(isPost(makePost(14, { media: [{ artifact_id: mediaId, alt: nonBmp.repeat(500), raw_url: rawUrl }] }))).toBe(true)
  expect(isPost(makePost(14, { media: [{ artifact_id: mediaId, alt: nonBmp.repeat(501), raw_url: rawUrl }] }))).toBe(false)

  // Link URL: max 2048 code points (preserving syntax/scheme checks).
  const urlPrefix = 'https://example.invalid/'
  const maxUrl = `${urlPrefix}${nonBmp.repeat(2048 - urlPrefix.length)}`
  const overUrl = `${urlPrefix}${nonBmp.repeat(2049 - urlPrefix.length)}`
  expect(isSafeHttpUrl(maxUrl)).toBe(true)
  expect(isSafeHttpUrl(overUrl)).toBe(false)
})

test('URL constructors build canonical API and app fallback URLs', () => {
  expect(profilesApiUrl()).toBe('/timeline/api/profiles')
  expect(profileApiUrl('alpha_1')).toBe('/timeline/api/profiles/alpha_1')
  expect(postApiUrl(hexId(1))).toBe(`/timeline/api/posts/${hexId(1)}`)

  expect(postsApiUrl()).toBe('/timeline/api/posts')
  expect(postsApiUrl({ before: 'djE6MTI' })).toBe('/timeline/api/posts?before=djE6MTI')
  expect(postsApiUrl({ profile: 'alpha_1' })).toBe('/timeline/api/posts?profile=alpha_1')
  expect(postsApiUrl({ before: 'djE6MTI', limit: 25, profile: 'alpha_1' })).toBe(
    '/timeline/api/posts?before=djE6MTI&limit=25&profile=alpha_1',
  )
  expect(postsApiUrl({ before: '', profile: null })).toBe('/timeline/api/posts')
  expect(() => postsApiUrl({ limit: 0 })).toThrow(RangeError)
  expect(() => postsApiUrl({ limit: 51 })).toThrow(RangeError)

  expect(timelineProfileHref('alpha_1')).toBe('/timeline/profile/alpha_1')
  expect(timelinePostHref(hexId(7))).toBe(`/timeline/post/${hexId(7)}`)
  expect(timelineFeedHref()).toBe('/timeline')
  expect(timelineFeedHref({ before: 'djE6MQ' })).toBe('/timeline?before=djE6MQ')
  expect(timelineFeedHref({ profile: 'alpha_1' })).toBe('/timeline/profile/alpha_1')
  expect(timelineFeedHref({ profile: 'alpha_1', before: 'djE6MQ' })).toBe('/timeline/profile/alpha_1?before=djE6MQ')

  expect(formatLinkLabel('https://example.invalid/')).toBe('example.invalid')
  expect(formatLinkLabel('https://example.invalid/pull/123')).toBe('example.invalid/pull/123')
  expect(formatLinkLabel('http://example.invalid/a/b?x=1')).toBe('example.invalid/a/b?x=1')
})

test('formatCompactTime formats relative and calendar timestamps deterministically', () => {
  const nowMs = Date.parse('2026-12-20T12:00:00Z')
  expect(formatCompactTime('2026-12-20T11:59:30Z', nowMs)).toBe('now')
  expect(formatCompactTime('2026-12-20T12:05:00Z', nowMs)).toBe('now')
  expect(formatCompactTime('2026-12-20T11:56:00Z', nowMs)).toBe('4m')
  expect(formatCompactTime('2026-12-20T09:00:00Z', nowMs)).toBe('3h')
  const olderSameYear = formatCompactTime('2026-11-10T12:00:00Z', nowMs)
  expect(olderSameYear).not.toContain('2026')
  const olderPriorYear = formatCompactTime('2025-11-10T12:00:00Z', nowMs)
  expect(olderPriorYear).toContain('2025')
})

test('mergePostPages and appendPostPage preserve newest-first order and deduplicate ids', () => {
  const p9 = makePost(9)
  const p8 = makePost(8)
  const p7 = makePost(7)
  const p6 = makePost(6)

  const page1: TimelinePostPage = { posts: [p9, p8], next_cursor: 'c8' }
  const page2: TimelinePostPage = { posts: [p8, p7, p7], next_cursor: 'c7' }
  const page3: TimelinePostPage = { posts: [p6], next_cursor: null }

  expect(mergePostPages([])).toEqual({ posts: [], nextCursor: null })
  const merged = mergePostPages([page1, page2, page3])
  expect(merged.posts.map((p) => p.id)).toEqual([p9.id, p8.id, p7.id, p6.id])
  expect(merged.nextCursor).toBeNull()

  const appended = appendPostPage([p9, p8], page2)
  expect(appended.posts.map((p) => p.id)).toEqual([p9.id, p8.id, p7.id])
  expect(appended.nextCursor).toBe('c7')
  expect(appended.addedCount).toBe(1)
  expect(appended.firstAddedId).toBe(p7.id)

  const allDupes = appendPostPage([p9, p8], { posts: [p8], next_cursor: null })
  expect(allDupes.addedCount).toBe(0)
  expect(allDupes.firstAddedId).toBeNull()
  expect(allDupes.nextCursor).toBeNull()
})

test('fetch wrappers classify 404, 422, 503, network, malformed payloads, and invalid params cleanly', async () => {
  const seen: Array<{ url: string; cache: RequestCache | undefined }> = []
  globalThis.fetch = (async (input: string | URL | Request, init?: RequestInit) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
    seen.push({ url, cache: init?.cache })
    if (url === '/timeline/api/profiles') return Response.json({ profiles: [makeProfile()] })
    if (url === '/timeline/api/profiles/missing') {
      return Response.json({ code: 'profile_not_found', detail: 'profile was not found.' }, { status: 404 })
    }
    if (url === `/timeline/api/posts/${hexId(404)}`) {
      return Response.json({ code: 'post_not_found', detail: 'post was not found.' }, { status: 404 })
    }
    if (url === '/timeline/api/posts?before=bad') {
      return Response.json({ code: 'invalid_cursor', detail: 'bad cursor' }, { status: 422 })
    }
    if (url === '/timeline/api/posts?profile=busy') {
      return Response.json({ code: 'busy', detail: 'retry' }, { status: 503 })
    }
    if (url === '/timeline/api/posts') {
      return Response.json({ posts: 'not-an-array', next_cursor: null })
    }
    throw new TypeError('network down')
  }) as typeof fetch

  const profiles = await listProfiles()
  expect(profiles.profiles).toHaveLength(1)
  expect(seen[0]).toEqual({ url: '/timeline/api/profiles', cache: 'no-store' })

  // Invalid handle and post id fail before hitting fetch.
  const callsBeforeInvalid = seen.length
  await expect(getProfile('../bad')).rejects.toMatchObject({
    name: 'TimelineApiError',
    kind: 'invalid',
    code: 'invalid_handle',
    retryable: false,
    message: 'invalid profile handle',
  })
  await expect(getPostDetail('not-hex32')).rejects.toMatchObject({
    name: 'TimelineApiError',
    kind: 'invalid',
    code: 'invalid_post_id',
    retryable: false,
    message: 'invalid post id',
  })
  expect(seen.length).toBe(callsBeforeInvalid)

  await expect(getProfile('missing')).rejects.toMatchObject({
    kind: 'not_found',
    status: 404,
    retryable: false,
    message: 'profile not found',
  })

  await expect(getPostDetail(hexId(404))).rejects.toMatchObject({
    kind: 'not_found',
    status: 404,
    retryable: false,
    message: 'post not found',
  })

  await expect(listPosts({ before: 'bad' })).rejects.toMatchObject({
    kind: 'invalid',
    status: 422,
    code: 'invalid_cursor',
    retryable: false,
    message: 'invalid cursor',
  })

  await expect(listPosts({ profile: 'busy' })).rejects.toMatchObject({
    kind: 'unavailable',
    status: 503,
    retryable: true,
    message: 'could not load posts',
  })

  await expect(listPosts()).rejects.toMatchObject({
    kind: 'unexpected',
    status: 200,
    retryable: true,
    message: 'could not load timeline',
  })

  await expect(listPosts({ profile: 'offline' })).rejects.toBeInstanceOf(TimelineApiError)
})
