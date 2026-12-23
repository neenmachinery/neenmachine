import { type InfiniteData, type InfiniteQueryObserverResult, useInfiniteQuery, useQuery } from '@tanstack/react-query'
import { type MouseEvent, useEffect, useId, useRef, useState } from 'react'
import { Link, useParams } from 'react-router'
import { SkeletonPage } from '../Skeleton'
import { date, Time } from '../Time'
import { Breadcrumb, Button, buttonStyle, focusStyle, LinkButton, PageHeader, PageState } from '../ui'
import { useUrlParams } from '../urlParams'
import {
  appendPostPage,
  formatCompactTime,
  formatLinkLabel,
  mergePostPages,
  postDetailQueryOptions,
  postsInfiniteQueryOptions,
  profileInitial,
  profileQueryOptions,
  profilesQueryOptions,
  TIMELINE_BASE,
  TimelineApiError,
  timelineFeedHref,
  timelinePostHref,
  timelineProfileHref,
  type TimelinePost,
  type TimelinePostMedia,
  type TimelinePostPage,
  type TimelineProfile,
  type TimelineProfileSummary,
} from './timelineApi'

const columnClass = 'timeline-page mx-auto box-border w-full max-w-[720px] px-gutter pt-6 pb-16 max-[700px]:pt-3'
const buttonLinkClass = `${buttonStyle} button min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse [@media(max-width:700px)]:min-h-target-coarse [@media(max-width:700px)]:min-w-target-coarse`
const filterLinkClass = 'inline-flex shrink-0 items-center justify-center border border-transparent px-2.5 font-mono text-xs text-muted no-underline aria-[current=page]:border-line-strong aria-[current=page]:bg-selected aria-[current=page]:font-medium aria-[current=page]:text-fg [@media(hover:hover)_and_(pointer:fine)]:hover:not-aria-[current=page]:bg-hover [@media(max-width:700px)]:min-h-target-coarse [@media(max-width:700px)]:min-w-target-coarse'
const backLinkClass = 'inline-flex items-center -ml-[6px] font-mono text-xs text-muted no-underline hover:text-fg hover:underline [@media(max-width:700px)]:min-h-target-coarse [@media(max-width:700px)]:min-w-target-coarse'
const touchLinkClass = '[@media(max-width:700px),(pointer:coarse)]:min-h-target-coarse'

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof TimelineApiError ? error.message : fallback
}

function isRetryableError(error: unknown): boolean {
  return !(error instanceof TimelineApiError) || error.retryable
}

function fullTimestamp(iso: string): string {
  const at = new Date(iso)
  return Number.isFinite(at.getTime()) ? date.format(at) : iso
}

const avatarSizeClass = {
  compact: 'size-7 text-xs',
  row: 'size-10 text-sm max-[700px]:size-9',
  header: 'size-16 text-xl max-[700px]:size-14 max-[700px]:text-lg',
} as const

function ProfileAvatar({
  profile,
  size = 'row',
}: {
  profile: TimelineProfileSummary
  size?: keyof typeof avatarSizeClass
}) {
  const [failedUrl, setFailedUrl] = useState<string | null>(null)
  const sizeClass = avatarSizeClass[size]
  const showImage = profile.avatar_url !== null && failedUrl !== profile.avatar_url

  if (showImage && profile.avatar_url !== null) {
    return (
      <img
        src={profile.avatar_url}
        alt=""
        aria-hidden="true"
        loading="lazy"
        decoding="async"
        data-avatar-img=""
        onError={() => setFailedUrl(profile.avatar_url)}
        className={`${sizeClass} block shrink-0 border border-line-strong bg-stripe object-cover`}
      />
    )
  }

  return (
    <div
      aria-hidden="true"
      data-avatar-fallback=""
      className={`${sizeClass} flex shrink-0 items-center justify-center border border-line-strong bg-stripe font-mono font-medium text-muted select-none`}
    >
      {profileInitial(profile)}
    </div>
  )
}

type MediaItemLayout = {
  unavailableClass: string
  linkClass: string
  frameClass: string
  imageClass: string
}

function postMediaLayout(count: number, index: number, compact: boolean): MediaItemLayout {
  const unavailableBase =
    'flex min-w-0 items-center justify-center border border-line-strong bg-stripe px-3 py-2 text-center font-mono text-xs text-muted'
  const gridFrameBase = 'relative block w-full overflow-hidden border border-line-strong bg-stripe'
  const gridImageClass = 'absolute inset-0 block h-full w-full object-contain'

  if (count === 1) {
    return {
      unavailableClass:
        'flex min-h-[44px] w-full items-center border border-line-strong bg-stripe px-3 py-2 font-mono text-xs text-muted',
      linkClass: `${focusStyle} block w-fit max-w-full min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse [@media(max-width:700px)]:min-h-target-coarse [@media(max-width:700px)]:min-w-target-coarse`,
      frameClass: 'flex max-w-full items-center justify-center overflow-hidden border border-line-strong bg-stripe',
      imageClass: compact
        ? 'block h-auto max-h-[240px] max-w-full object-contain'
        : 'block h-auto max-h-[420px] max-[700px]:max-h-[320px] max-w-full object-contain',
    }
  }

  if (count === 3 && index === 0) {
    return {
      unavailableClass: `${unavailableBase} row-span-2 h-full min-h-[56px]`,
      linkClass: `${focusStyle} block min-w-0 min-h-target-coarse row-span-2 h-full`,
      frameClass: `${gridFrameBase} ${
        compact
          ? 'h-full min-h-[120px] max-h-[326px]'
          : 'h-full min-h-[160px] max-h-[414px] max-[700px]:min-h-[120px]'
      }`,
      imageClass: gridImageClass,
    }
  }

  const defaultMaxHeight = count === 3 ? 'max-h-[204px]' : 'max-h-[240px]'
  const maxHeight = compact ? 'max-h-[160px]' : defaultMaxHeight

  return {
    unavailableClass: `${unavailableBase} min-h-[56px]`,
    linkClass: `${focusStyle} block min-w-0 min-h-target-coarse`,
    frameClass: `${gridFrameBase} aspect-[4/3] ${maxHeight}`,
    imageClass: gridImageClass,
  }
}

function PostMediaItem({
  item,
  count,
  index,
  compact,
}: {
  item: TimelinePostMedia
  count: number
  index: number
  compact: boolean
}) {
  const [failedUrl, setFailedUrl] = useState<string | null>(null)
  const layout = postMediaLayout(count, index, compact)

  if (failedUrl === item.raw_url) {
    return (
      <div
        role="img"
        aria-label={`image unavailable: ${item.alt}`}
        data-media-unavailable={item.artifact_id}
        className={layout.unavailableClass}
      >
        <span>image unavailable</span>
      </div>
    )
  }

  return (
    <a
      href={item.raw_url}
      rel="noreferrer"
      data-media-link={item.artifact_id}
      className={layout.linkClass}
    >
      <span className={layout.frameClass}>
        <img
          src={item.raw_url}
          alt={item.alt}
          loading="lazy"
          decoding="async"
          onError={() => setFailedUrl(item.raw_url)}
          className={layout.imageClass}
        />
      </span>
    </a>
  )
}

function PostMediaGrid({
  media,
  compact,
}: {
  media: readonly TimelinePostMedia[]
  compact: boolean
}) {
  if (media.length === 0) return null
  return (
    <div
      data-timeline-media=""
      data-media-count={media.length}
      className={
        media.length === 1
          ? 'mt-2.5 min-w-0'
          : 'mt-2.5 grid min-w-0 grid-cols-2 gap-1.5'
      }
    >
      {media.map((item, index) => (
        <PostMediaItem
          key={item.artifact_id}
          item={item}
          count={media.length}
          index={index}
          compact={compact}
        />
      ))}
    </div>
  )
}

function PostRow({
  post,
  nowMs,
  showReplyContext = true,
  compact = false,
  selected = false,
}: {
  post: TimelinePost
  nowMs: number
  showReplyContext?: boolean
  compact?: boolean
  selected?: boolean
}) {
  const full = fullTimestamp(post.created_at)
  const compactWhen = formatCompactTime(post.created_at, nowMs)
  return (
    <article
      id={`post-${post.id}`}
      data-post-id={post.id}
      className={
        compact
          ? 'grid min-w-0 grid-cols-[28px_minmax(0,1fr)] items-start gap-x-2.5'
          : selected
            ? 'grid min-w-0 grid-cols-[40px_minmax(0,1fr)] max-[700px]:grid-cols-[36px_minmax(0,1fr)] items-start gap-x-3 border-b border-line-strong py-4'
            : 'grid min-w-0 grid-cols-[40px_minmax(0,1fr)] max-[700px]:grid-cols-[36px_minmax(0,1fr)] items-start gap-x-3 py-4'
      }
    >
      <ProfileAvatar profile={post.profile} size={compact ? 'compact' : 'row'} />
      <div className="min-w-0">
        <header className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5">
          <Link
            to={timelineProfileHref(post.profile.handle)}
            className={`${focusStyle} inline-flex min-w-0 max-w-full flex-wrap items-center gap-x-1.5 text-fg no-underline hover:underline ${touchLinkClass}`}
          >
            <span className="font-mono text-sm font-medium text-fg wrap-anywhere">{post.profile.display_name}</span>
            <span className="font-mono text-xs text-muted wrap-anywhere">@{post.profile.handle}</span>
          </Link>
          <span aria-hidden="true" className="font-mono text-xs text-muted">·</span>
          <Link
            to={timelinePostHref(post.id)}
            data-post-permalink=""
            aria-label={full}
            className={`${focusStyle} inline-flex items-center font-mono text-2xs text-muted no-underline hover:underline ${touchLinkClass} [@media(max-width:700px),(pointer:coarse)]:min-w-target-coarse`}
          >
            <time dateTime={post.created_at} title={full}>{compactWhen}</time>
          </Link>
        </header>
        {showReplyContext && post.reply_to && (
          <p className="mt-1 mb-0 min-w-0 font-mono text-2xs text-muted wrap-anywhere">
            <Link
              to={timelinePostHref(post.reply_to.id)}
              className={`${focusStyle} inline-flex max-w-full items-center text-muted no-underline hover:text-fg hover:underline ${touchLinkClass}`}
            >
              reply to @{post.reply_to.profile.handle}
            </Link>
          </p>
        )}
        <p className={`${compact ? 'mt-1 text-sm/[1.5]' : 'mt-1.5 text-base/[1.6]'} mb-0 min-w-0 font-mono text-fg whitespace-pre-wrap wrap-anywhere`}>
          {post.body}
        </p>
        {post.links.length > 0 && (
          <ul className="mt-2 mb-0 flex list-none flex-col gap-1 p-0">
            {post.links.map((url) => (
              <li key={url} className="min-w-0">
                <a
                  href={url}
                  rel="noreferrer"
                  className={`${focusStyle} inline-flex max-w-full items-center font-mono text-xs text-muted underline underline-offset-[.2em] wrap-anywhere hover:text-fg ${touchLinkClass}`}
                >
                  {formatLinkLabel(url)}
                </a>
              </li>
            ))}
          </ul>
        )}
        <PostMediaGrid media={post.media} compact={compact} />
        {selected && (
          <p className="mt-3 mb-0 font-mono text-2xs text-muted">
            <Time iso={post.created_at} />
          </p>
        )}
      </div>
    </article>
  )
}

type PendingFocus = { kind: 'post'; id: string } | { kind: 'last' } | { kind: 'empty' } | null

type LoadOlderOutcome = {
  pendingMinPages: number
  addedCount: number
  pendingFocus: PendingFocus
  announcement: string
}

function resolvePendingFocus(
  appended: ReturnType<typeof appendPostPage>,
  shouldRecoverFocus: boolean,
): PendingFocus {
  if (appended.nextCursor !== null || !shouldRecoverFocus) return null
  if (appended.firstAddedId !== null) return { kind: 'post', id: appended.firstAddedId }
  return appended.posts.length === 0 ? { kind: 'empty' } : { kind: 'last' }
}

function decideLoadOlderOutcome(
  result: InfiniteQueryObserverResult<InfiniteData<TimelinePostPage>>,
  currentPosts: readonly TimelinePost[],
  prevPageCount: number,
  shouldRecoverFocus: boolean,
): LoadOlderOutcome {
  if (result.isError || result.isFetchNextPageError) {
    return {
      pendingMinPages: 0,
      addedCount: 0,
      pendingFocus: null,
      announcement: 'could not load older posts',
    }
  }

  const nextPages = result.data?.pages
  if (!nextPages || nextPages.length <= prevPageCount) {
    return {
      pendingMinPages: 0,
      addedCount: 0,
      pendingFocus: null,
      announcement: '',
    }
  }

  const appended = appendPostPage(currentPosts, nextPages[nextPages.length - 1])
  const announcement = appended.nextCursor === null
    ? `${appended.addedCount} more loaded, end of timeline`
    : `${appended.addedCount} more loaded`

  return {
    pendingMinPages: nextPages.length,
    addedCount: appended.addedCount,
    pendingFocus: resolvePendingFocus(appended, shouldRecoverFocus),
    announcement,
  }
}

function TimelineFeedSection({
  profileHandle,
  initialBefore,
  pages,
  isFetchingNextPage,
  isFetchNextPageError,
  onLoadOlder,
  clockNow,
}: {
  profileHandle: string | null
  initialBefore: string | null
  pages: readonly TimelinePostPage[]
  isFetchingNextPage: boolean
  isFetchNextPageError: boolean
  onLoadOlder: () => Promise<InfiniteQueryObserverResult<InfiniteData<TimelinePostPage>>>
  clockNow: number
}) {
  const scopeKey = `${profileHandle ?? ''}\0${initialBefore ?? ''}`
  const [moreStatus, setMoreStatus] = useState<{
    scopeKey: string
    busy: boolean
    announcement: string
  }>(() => ({ scopeKey, busy: false, announcement: '' }))

  const inFlightRef = useRef(false)
  const pendingMinPagesRef = useRef(0)
  const scopeGenRef = useRef(0)
  const loadMoreRef = useRef<HTMLAnchorElement>(null)
  const loadMoreFocusedRef = useRef(false)
  const listRef = useRef<HTMLOListElement>(null)
  const emptyRef = useRef<HTMLParagraphElement>(null)
  const pendingFocusRef = useRef<PendingFocus>(null)

  useEffect(() => {
    const gen = ++scopeGenRef.current
    inFlightRef.current = false
    pendingMinPagesRef.current = 0
    loadMoreFocusedRef.current = false
    pendingFocusRef.current = null
    return () => {
      if (scopeGenRef.current === gen) scopeGenRef.current = gen + 1
      inFlightRef.current = false
      pendingMinPagesRef.current = 0
      loadMoreFocusedRef.current = false
      pendingFocusRef.current = null
    }
  }, [scopeKey])

  useEffect(() => {
    if (pendingMinPagesRef.current > 0 && pages.length >= pendingMinPagesRef.current) {
      pendingMinPagesRef.current = 0
    }
  }, [pages.length])

  const activeMore = moreStatus.scopeKey === scopeKey
    ? moreStatus
    : { scopeKey, busy: false, announcement: '' }
  const busy = activeMore.busy || isFetchingNextPage
  const failed = !busy && isFetchNextPageError

  const merged = mergePostPages(pages)
  const { posts, nextCursor } = merged

  useEffect(() => {
    const target = pendingFocusRef.current
    if (!target || nextCursor !== null) return
    pendingFocusRef.current = null
    loadMoreFocusedRef.current = false
    if (target.kind === 'post') {
      const link = listRef.current?.querySelector<HTMLElement>(`[data-post-id="${target.id}"] a`)
      if (link) {
        link.focus()
        return
      }
    }
    if (target.kind === 'last') {
      const rows = listRef.current?.querySelectorAll<HTMLElement>('article a')
      const last = rows && rows.length > 0 ? rows[rows.length - 1] : null
      if (last) {
        last.focus()
        return
      }
    }
    emptyRef.current?.focus()
  }, [moreStatus, pages, nextCursor])

  const handleLoadOlder = (event: MouseEvent<HTMLAnchorElement>) => {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
    event.preventDefault()
    if (
      busy
      || inFlightRef.current
      || isFetchingNextPage
      || nextCursor === null
      || pages.length < pendingMinPagesRef.current
    ) {
      return
    }

    inFlightRef.current = true
    pendingMinPagesRef.current = pages.length + 1
    const gen = scopeGenRef.current
    const currentPosts = posts
    const prevPageCount = pages.length
    const loadMoreNode = loadMoreRef.current
    if (loadMoreNode && document.activeElement === loadMoreNode) {
      loadMoreFocusedRef.current = true
    }

    setMoreStatus({ scopeKey, busy: true, announcement: 'loading…' })

    void onLoadOlder().then(
      (result) => {
        if (scopeGenRef.current !== gen) return
        inFlightRef.current = false
        const shouldRecoverFocus =
          (loadMoreNode !== null && document.activeElement === loadMoreNode)
          || (loadMoreFocusedRef.current && (document.activeElement === document.body || document.activeElement === null))
        const outcome = decideLoadOlderOutcome(result, currentPosts, prevPageCount, shouldRecoverFocus)
        pendingMinPagesRef.current = outcome.pendingMinPages
        if (outcome.pendingFocus !== null) pendingFocusRef.current = outcome.pendingFocus
        setMoreStatus({ scopeKey, busy: false, announcement: outcome.announcement })
      },
      () => {
        if (scopeGenRef.current !== gen) return
        inFlightRef.current = false
        pendingMinPagesRef.current = 0
        setMoreStatus({ scopeKey, busy: false, announcement: 'could not load older posts' })
      },
    )
  }

  return (
    <section className="min-w-0">
      {posts.length === 0 && nextCursor === null ? (
        <p
          ref={emptyRef}
          tabIndex={-1}
          className={`${focusStyle} m-0 py-8 font-mono text-sm text-muted`}
        >
          no posts yet
        </p>
      ) : (
        <ol ref={listRef} className="m-0 list-none p-0">
          {posts.map((post) => (
            <li key={post.id} className="border-b border-line-strong">
              <PostRow post={post} nowMs={clockNow} />
            </li>
          ))}
        </ol>
      )}
      {nextCursor !== null && (
        <div className="timeline-load-more flex flex-wrap items-center gap-3 pt-5">
          <a
            ref={loadMoreRef}
            href={timelineFeedHref({ profile: profileHandle, before: nextCursor })}
            data-primitive=""
            data-ui="button"
            data-timeline-load-older=""
            className={`${buttonLinkClass} min-w-[14ch] px-4`}
            onClick={handleLoadOlder}
            onFocus={() => { loadMoreFocusedRef.current = true }}
            onBlur={() => { loadMoreFocusedRef.current = false }}
            aria-disabled={busy || undefined}
            aria-busy={busy || undefined}
          >
            {busy ? 'loading…' : 'load older'}
          </a>
          {failed && (
            <span className="font-mono text-xs text-danger" aria-hidden="true">
              could not load older posts
            </span>
          )}
        </div>
      )}
      <p className="sr-only" role="status" aria-live="polite">
        {activeMore.announcement}
      </p>
    </section>
  )
}

function ProfileNav({
  profiles,
  failed,
  onRetry,
}: {
  profiles: TimelineProfile[]
  failed: boolean
  onRetry: () => void
}) {
  return (
    <div className="mt-3 border-b border-line-strong pb-2">
      <nav aria-label="profiles" className="-mx-(--focus-space) overflow-x-auto p-(--focus-space)">
        <div className="flex w-max min-w-full items-center gap-1">
          <LinkButton to={TIMELINE_BASE} end className={filterLinkClass}>
            all
          </LinkButton>
          {profiles.map((profile) => (
            <LinkButton
              key={profile.handle}
              to={timelineProfileHref(profile.handle)}
              className={filterLinkClass}
            >
              @{profile.handle}
            </LinkButton>
          ))}
        </div>
      </nav>
      {failed && (
        <div role="alert" className="mt-2 flex flex-wrap items-center gap-3 font-mono text-xs text-danger">
          <span>could not load profiles</span>
          <Button onClick={onRetry}>retry</Button>
        </div>
      )}
    </div>
  )
}

export function Component() {
  const before = useUrlParams().get('before') || null
  const [clockNow] = useState(() => Date.now())
  const profilesQuery = useQuery(profilesQueryOptions())
  const postsQuery = useInfiniteQuery(postsInfiniteQueryOptions({ before }))

  if (postsQuery.isPending) {
    return <SkeletonPage name="timeline" shape="list-detail" />
  }

  if (!postsQuery.data) {
    const retryable = isRetryableError(postsQuery.error)
    return (
      <PageState
        title="timeline"
        role="alert"
        message={errorMessage(postsQuery.error, 'could not load timeline')}
        action={
          retryable ? (
            <Button
              onClick={() => {
                void postsQuery.refetch()
                if (profilesQuery.isError) void profilesQuery.refetch()
              }}
            >
              retry
            </Button>
          ) : (
            <Link data-primitive="" data-ui="button" className={buttonLinkClass} to={TIMELINE_BASE}>
              back
            </Link>
          )
        }
      />
    )
  }

  return (
    <main className={columnClass}>
      <title>timeline · neenmachine</title>
      <PageHeader title="timeline" description={null} />
      <ProfileNav
        profiles={profilesQuery.data?.profiles ?? []}
        failed={profilesQuery.isError}
        onRetry={() => void profilesQuery.refetch()}
      />
      <TimelineFeedSection
        profileHandle={null}
        initialBefore={before}
        pages={postsQuery.data.pages}
        isFetchingNextPage={postsQuery.isFetchingNextPage}
        isFetchNextPageError={postsQuery.isFetchNextPageError}
        onLoadOlder={() => postsQuery.fetchNextPage()}
        clockNow={clockNow}
      />
    </main>
  )
}

export function ProfileComponent() {
  const { handle = '' } = useParams()
  const before = useUrlParams().get('before') || null
  const [clockNow] = useState(() => Date.now())

  const profileQuery = useQuery(profileQueryOptions(handle))
  const postsQuery = useInfiniteQuery({
    ...postsInfiniteQueryOptions({ profile: handle, before }),
    enabled: profileQuery.isSuccess,
  })

  if (profileQuery.isPending) {
    return <SkeletonPage name="timeline" shape="list-detail" />
  }

  if (profileQuery.isError) {
    const retryable = isRetryableError(profileQuery.error)
    return (
      <PageState
        title="timeline"
        role="alert"
        message={errorMessage(profileQuery.error, 'could not load profile')}
        action={
          retryable ? (
            <div className="flex flex-wrap items-center gap-2">
              <Button onClick={() => void profileQuery.refetch()}>retry</Button>
              <Link data-primitive="" data-ui="button" className={buttonLinkClass} to={TIMELINE_BASE}>
                back
              </Link>
            </div>
          ) : (
            <Link data-primitive="" data-ui="button" className={buttonLinkClass} to={TIMELINE_BASE}>
              back
            </Link>
          )
        }
      />
    )
  }

  const profile = profileQuery.data

  return (
    <main className={columnClass}>
      <title>{`@${profile.handle} · timeline · neenmachine`}</title>
      <div className="mb-2">
        <Breadcrumb to={TIMELINE_BASE} className={backLinkClass}>
          back
        </Breadcrumb>
      </div>
      <header className="flex min-w-0 items-start gap-4 border-b border-line-strong pb-4 max-[700px]:gap-3">
        <ProfileAvatar profile={profile} size="header" />
        <div className="min-w-0 flex-1">
          <h1 tabIndex={-1} className="m-0 font-mono text-title font-normal tracking-[-.01em] text-fg wrap-anywhere max-[700px]:text-2xl">
            {profile.display_name}
          </h1>
          <p className="mt-1 mb-0 font-mono text-sm text-muted wrap-anywhere">@{profile.handle}</p>
          {profile.bio.length > 0 && (
            <p className="mt-2.5 mb-0 font-mono text-base/[1.6] text-fg whitespace-pre-wrap wrap-anywhere">
              {profile.bio}
            </p>
          )}
        </div>
      </header>
      {postsQuery.isPending ? (
        <p className="m-0 py-8 font-mono text-sm text-muted" role="status">
          loading…
        </p>
      ) : !postsQuery.data ? (
        <div role="alert" className="flex flex-wrap items-center gap-3 py-8 font-mono text-sm text-danger">
          <span>{errorMessage(postsQuery.error, 'could not load posts')}</span>
          {isRetryableError(postsQuery.error) ? (
            <Button onClick={() => void postsQuery.refetch()}>retry</Button>
          ) : (
            <Link
              data-primitive=""
              data-ui="button"
              className={buttonLinkClass}
              to={timelineProfileHref(profile.handle)}
            >
              back
            </Link>
          )}
        </div>
      ) : (
        <TimelineFeedSection
          profileHandle={profile.handle}
          initialBefore={before}
          pages={postsQuery.data.pages}
          isFetchingNextPage={postsQuery.isFetchingNextPage}
          isFetchNextPageError={postsQuery.isFetchNextPageError}
          onLoadOlder={() => postsQuery.fetchNextPage()}
          clockNow={clockNow}
        />
      )}
    </main>
  )
}

export function PostComponent() {
  const { id = '' } = useParams()
  const [clockNow] = useState(() => Date.now())
  const repliesHeadingId = useId()
  const detailQuery = useQuery(postDetailQueryOptions(id))

  if (detailQuery.isPending) {
    return <SkeletonPage name="timeline" shape="list-detail" />
  }

  if (detailQuery.isError) {
    const retryable = isRetryableError(detailQuery.error)
    return (
      <PageState
        title="timeline"
        role="alert"
        message={errorMessage(detailQuery.error, 'could not load post')}
        action={
          retryable ? (
            <div className="flex flex-wrap items-center gap-2">
              <Button onClick={() => void detailQuery.refetch()}>retry</Button>
              <Link data-primitive="" data-ui="button" className={buttonLinkClass} to={TIMELINE_BASE}>
                back
              </Link>
            </div>
          ) : (
            <Link data-primitive="" data-ui="button" className={buttonLinkClass} to={TIMELINE_BASE}>
              back
            </Link>
          )
        }
      />
    )
  }

  const { post, parent, replies, reply_count } = detailQuery.data

  return (
    <main className={columnClass}>
      <title>{`@${post.profile.handle} · timeline · neenmachine`}</title>
      <h1 tabIndex={-1} className="sr-only">post</h1>
      <div className="mb-3">
        <Breadcrumb to={TIMELINE_BASE} className={backLinkClass}>
          back
        </Breadcrumb>
      </div>
      {parent && (
        <section
          aria-label="parent post"
          className="mb-4 border border-line-strong bg-stripe px-3 py-2.5"
        >
          <PostRow post={parent} nowMs={clockNow} showReplyContext={false} compact />
        </section>
      )}
      <PostRow post={post} nowMs={clockNow} showReplyContext={!parent} selected />
      <section aria-labelledby={repliesHeadingId} className="min-w-0 pt-5">
        <div className="flex flex-wrap items-baseline justify-between gap-2 border-b border-line-strong pb-2">
          <h2 id={repliesHeadingId} className="m-0 font-mono text-sm font-medium text-muted">
            replies
          </h2>
          {reply_count > replies.length && (
            <span className="font-mono text-2xs text-muted">
              {replies.length} of {reply_count}
            </span>
          )}
        </div>
        {replies.length === 0 ? (
          <p className="m-0 py-6 font-mono text-sm text-muted">no replies yet</p>
        ) : (
          <ol className="m-0 list-none p-0">
            {replies.map((reply) => (
              <li key={reply.id} className="border-b border-line-strong">
                <PostRow post={reply} nowMs={clockNow} showReplyContext={false} />
              </li>
            ))}
          </ol>
        )}
      </section>
    </main>
  )
}
