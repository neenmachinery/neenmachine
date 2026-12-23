import { useQuery } from '@tanstack/react-query'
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
  isAbortError,
  listPosts,
  mergePostPages,
  postDetailQueryOptions,
  postsPageQueryOptions,
  profileQueryOptions,
  profilesQueryOptions,
  TIMELINE_BASE,
  TimelineApiError,
  timelineFeedHref,
  timelinePostHref,
  timelineProfileHref,
  type TimelinePost,
  type TimelinePostPage,
  type TimelineProfile,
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
      className={compact ? 'min-w-0' : selected ? 'min-w-0 py-4 border-b border-line-strong' : 'min-w-0 py-4'}
    >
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
      {selected && (
        <p className="mt-3 mb-0 font-mono text-2xs text-muted">
          <Time iso={post.created_at} />
        </p>
      )}
    </article>
  )
}

type PendingFocus = { kind: 'post'; id: string } | { kind: 'last' } | { kind: 'empty' } | null

function TimelineFeedSection({
  profileHandle,
  initialBefore,
  firstPage,
  clockNow,
}: {
  profileHandle: string | null
  initialBefore: string | null
  firstPage: TimelinePostPage
  clockNow: number
}) {
  const scopeKey = `${profileHandle ?? ''}\0${initialBefore ?? ''}`
  const [olderState, setOlderState] = useState<{ scopeKey: string; pages: TimelinePostPage[] }>(() => ({
    scopeKey,
    pages: [],
  }))
  const [moreStatus, setMoreStatus] = useState<{
    scopeKey: string
    busy: boolean
    failed: boolean
    announcement: string
  }>(() => ({ scopeKey, busy: false, failed: false, announcement: '' }))

  const inFlightRef = useRef(false)
  const scopeGenRef = useRef(0)
  const loadMoreCtrlRef = useRef<AbortController | null>(null)
  const loadMoreRef = useRef<HTMLAnchorElement>(null)
  const listRef = useRef<HTMLOListElement>(null)
  const emptyRef = useRef<HTMLParagraphElement>(null)
  const pendingFocusRef = useRef<PendingFocus>(null)

  useEffect(() => {
    const gen = ++scopeGenRef.current
    inFlightRef.current = false
    pendingFocusRef.current = null
    return () => {
      if (scopeGenRef.current === gen) scopeGenRef.current = gen + 1
      loadMoreCtrlRef.current?.abort()
      loadMoreCtrlRef.current = null
      inFlightRef.current = false
      pendingFocusRef.current = null
    }
  }, [scopeKey])

  const activeOlderPages = olderState.scopeKey === scopeKey ? olderState.pages : []
  const activeMore = moreStatus.scopeKey === scopeKey
    ? moreStatus
    : { scopeKey, busy: false, failed: false, announcement: '' }

  const merged = mergePostPages([firstPage, ...activeOlderPages])
  const { posts, nextCursor } = merged

  useEffect(() => {
    const target = pendingFocusRef.current
    if (!target) return
    pendingFocusRef.current = null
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
  }, [olderState])

  const handleLoadOlder = (event: MouseEvent<HTMLAnchorElement>) => {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
    event.preventDefault()
    if (inFlightRef.current || nextCursor === null) return

    inFlightRef.current = true
    const gen = scopeGenRef.current
    const ctrl = new AbortController()
    loadMoreCtrlRef.current = ctrl
    const currentPosts = posts
    const cursorToFetch = nextCursor

    setMoreStatus({ scopeKey, busy: true, failed: false, announcement: 'loading…' })

    void listPosts({ profile: profileHandle, before: cursorToFetch }, ctrl.signal).then(
      (nextPage) => {
        if (ctrl.signal.aborted || scopeGenRef.current !== gen) return
        if (loadMoreCtrlRef.current === ctrl) loadMoreCtrlRef.current = null
        inFlightRef.current = false

        const appended = appendPostPage(currentPosts, nextPage)
        if (nextPage.next_cursor === null && document.activeElement === loadMoreRef.current) {
          if (appended.firstAddedId !== null) {
            pendingFocusRef.current = { kind: 'post', id: appended.firstAddedId }
          } else if (appended.posts.length === 0) {
            pendingFocusRef.current = { kind: 'empty' }
          } else {
            pendingFocusRef.current = { kind: 'last' }
          }
        }

        setOlderState((prev) => ({
          scopeKey,
          pages: prev.scopeKey === scopeKey ? [...prev.pages, nextPage] : [nextPage],
        }))
        setMoreStatus({
          scopeKey,
          busy: false,
          failed: false,
          announcement: nextPage.next_cursor === null
            ? `${appended.addedCount} more loaded, end of timeline`
            : `${appended.addedCount} more loaded`,
        })
      },
      (error) => {
        if (ctrl.signal.aborted || scopeGenRef.current !== gen || isAbortError(error)) return
        if (loadMoreCtrlRef.current === ctrl) loadMoreCtrlRef.current = null
        inFlightRef.current = false
        setMoreStatus({ scopeKey, busy: false, failed: true, announcement: 'could not load older posts' })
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
            aria-disabled={activeMore.busy || undefined}
            aria-busy={activeMore.busy || undefined}
          >
            {activeMore.busy ? 'loading…' : 'load older'}
          </a>
          {activeMore.failed && (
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
  const postsQuery = useQuery(postsPageQueryOptions({ before }))

  if (postsQuery.isPending) {
    return <SkeletonPage name="timeline" shape="list-detail" />
  }

  if (postsQuery.isError) {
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
        firstPage={postsQuery.data}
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
  const postsQuery = useQuery({
    ...postsPageQueryOptions({ profile: handle, before }),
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
      <header className="min-w-0 border-b border-line-strong pb-4">
        <h1 tabIndex={-1} className="m-0 font-mono text-title font-normal tracking-[-.01em] text-fg wrap-anywhere max-[700px]:text-2xl">
          {profile.display_name}
        </h1>
        <p className="mt-1 mb-0 font-mono text-sm text-muted wrap-anywhere">@{profile.handle}</p>
        {profile.bio.length > 0 && (
          <p className="mt-2.5 mb-0 font-mono text-base/[1.6] text-fg whitespace-pre-wrap wrap-anywhere">
            {profile.bio}
          </p>
        )}
      </header>
      {postsQuery.isPending ? (
        <p className="m-0 py-8 font-mono text-sm text-muted" role="status">
          loading…
        </p>
      ) : postsQuery.isError ? (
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
          firstPage={postsQuery.data}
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
