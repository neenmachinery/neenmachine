import { type ReactNode, useLayoutEffect, useRef } from 'react'
import { focusLanding, PageHeader, useFinderColumns } from './ui'

export type Shape = 'home' | 'list-detail' | 'finder' | 'chat' | 'tasks' | 'trash'

const eight = Array.from({ length: 8 }, (_, index) => index)

export function SkeletonDetail({ className = '' }: { className?: string }) {
  return <div className={`skeleton-detail grid min-w-0 content-start gap-4 px-gutter py-4 [.skeleton-layout>&]:border-s [.skeleton-layout>&]:border-solid [.skeleton-layout>&]:border-line-soft [@media(max-width:700px)]:[.with-detail>&]:border-s-0 [&>i]:block [&>i]:h-2 [&>i]:w-[min(100%,48ch)] [&>i]:bg-line-soft [&>i:nth-child(3n)]:mb-2 [&>i:nth-child(3n)]:w-[min(45%,20ch)] [.skeleton-body[data-shape=chat]_&>i]:m-0 [.skeleton-body[data-shape=chat]_&>i]:h-[calc(var(--spacing-row)+12px)] [.skeleton-body[data-shape=chat]_&>i]:w-3/5 [.skeleton-body[data-shape=chat]_&>i:nth-child(even)]:w-[48%] [.skeleton-body[data-shape=chat]_&>i:nth-child(even)]:justify-self-end ${className}`} aria-hidden="true">
    {eight.map((i) => <i key={i} />)}
  </div>
}

function useSkeletonLayout(shape: Shape, search: string) {
  const params = new URLSearchParams(search)
  const view = params.get('view')
  // Artifacts Trash is a grouped list of two-line rows, not Finder columns.
  if (shape === 'finder' && view === 'trash') shape = 'trash'
  const columns = useFinderColumns(shape === 'finder' ? params.get('q') ?? '' : 'list')
  const detail = params.has('id')
  return {
    shape: shape === 'chat' && view !== null && view !== 'messages' ? 'list-detail' : shape,
    layout: columns ? 'columns' : 'list',
    detail,
    grouped: shape === 'tasks' || shape === 'trash' || (shape === 'finder' && !columns),
    showDetail: detail || columns,
  }
}

export function SkeletonBody({ shape, search = '', status = 'loading…' }: { shape: Shape; search?: string; status?: string }) {
  const body = useSkeletonLayout(shape, search)
  return <>
    {status && <span className="sr-only" role="status">{status}</span>}
    <div className="skeleton-body [&_i]:block [&_i]:h-2 [&_i]:min-w-0 [&_i]:bg-line-soft" data-shape={body.shape} data-layout={body.layout} aria-hidden="true">
      {shape === 'tasks' && <div className="filter-bar skeleton-filters flex shrink-0 flex-wrap items-center gap-1.5 border-b border-solid border-line-soft px-gutter py-2 [&>i]:h-control [&>i]:w-[min(12ch,20vw)] [&>i]:bg-line-soft"><i /><i /><i /><i /></div>}
      {shape === 'home' && <div className="skeleton-summary m-0 flex min-h-row items-center px-gutter py-3 [&>i]:w-[14ch]"><i /></div>}
      <div className={`skeleton-layout grid grid-cols-[minmax(0,1fr)] ${body.detail ? 'with-detail [@media(min-width:701px)]:grid-cols-[minmax(0,1fr)_min(46%,44rem)] [@media(min-width:701px)]:[.skeleton-body[data-shape=chat]_&]:grid-cols-[min(36%,24rem)_minmax(0,1fr)]' : ''} [.skeleton-body[data-layout=columns]_&]:grid-cols-[216px_minmax(0,1fr)]`}>
        <div className="skeleton-list [@media(max-width:700px)]:[.with-detail>&]:hidden [.skeleton-body[data-layout=columns]_&]:bg-canvas [.skeleton-body[data-layout=columns]_&]:p-1">
          {body.grouped && <div className="group-label box-border flex h-(--group-label-height) items-center border-b border-solid border-line-soft bg-canvas px-gutter [&>i]:w-[14ch]"><i /></div>}
          {eight.map((i) => <div className="skeleton-row box-border grid h-row grid-cols-[16px_minmax(0,1fr)_min(12%,9ch)] items-center gap-2.5 border-b border-solid border-line-soft px-gutter [&>i:nth-child(2)]:w-3/5 [&>i:nth-child(2)]:max-w-[34ch] even:[&>i:nth-child(2)]:w-[42%] [.skeleton-body[data-layout=columns]_&]:h-control [.skeleton-body[data-layout=columns]_&]:grid-cols-[16px_1fr_8px] [.skeleton-body[data-layout=columns]_&]:border-0 [.skeleton-body[data-layout=columns]_&]:px-2 [.skeleton-body[data-layout=columns]_&>i:last-child]:hidden [.skeleton-body[data-shape=chat]_&]:h-[calc(var(--spacing-row)+12px)] [.skeleton-body[data-shape=trash]_&]:h-[calc(var(--spacing-row)+10.5px)] [@media(max-width:700px)]:[.skeleton-body[data-shape=trash]_&]:h-[calc(var(--spacing-row)+9px)] [.skeleton-body[data-shape=trash]_&>i:nth-child(4)]:col-start-2 [.skeleton-body[data-shape=trash]_&>i:nth-child(4)]:w-[30%]" key={i}><i /><i /><i /><i /></div>)}
        </div>
        {body.showDetail && <SkeletonDetail />}
      </div>
    </div>
  </>
}

export function SkeletonPage({ name, shape, search, actions, pending, status = `loading ${name}…`, error }: {
  name: string; shape: Shape; search?: string; actions?: ReactNode; pending?: boolean; status?: string; error?: ReactNode
}) {
  const main = useRef<HTMLElement>(null)
  // The pending skeleton hides the page it replaces (in the shell). Focus held in that page, or lost to the body (a
  // palette pick), moves to this heading; the shell moves it on to the new page's heading at commit. Focus in the shell
  // stays put.
  useLayoutEffect(() => {
    const skeleton = main.current!
    const held = document.activeElement
    if (!pending || !held || skeleton.contains(held) || (held !== document.body && !skeleton.parentElement!.contains(held))) return
    focusLanding(skeleton.querySelector('h1')!)
  }, [pending])
  return <main ref={main} className={`skeleton-page [.content>&]:min-h-full [.content>&]:max-w-none [.content>&]:p-0 [&_.page-header]:shrink-0 [&_.skeleton-actions]:flex [&_.skeleton-actions]:items-center [&_.skeleton-actions]:gap-2 [&_.skeleton-actions_i]:block [&_.skeleton-actions_i]:h-control [&_.skeleton-actions_i]:w-[min(12ch,20vw)] [&_.skeleton-actions_i]:bg-line-soft${pending ? ' route-pending' : ''}${shape === 'tasks' ? ' tasks [.content>&]:flex [.content>&]:h-full [.content>&]:max-w-none [.content>&]:flex-col [.content>&]:p-0' : shape === 'finder' ? ' artifacts @container/artifacts [.content>&]:flex [.content>&]:h-full [.content>&]:flex-col [&_.page-header_h1]:flex [&_.page-header_h1]:min-w-0 [&_.page-header_h1]:flex-[1_1_18rem] [&_.page-header_h1]:items-center [&_.page-header_h1]:gap-1 [&_.page-actions]:shrink-0 [&_.artifact-search_i]:w-[min(28ch,45vw)] [@container_artifacts_(max-width:1247px)]:pointer-fine:[&_.page-header]:h-auto [@container_artifacts_(max-width:1247px)]:pointer-fine:[&_.page-header]:flex-wrap [@container_artifacts_(max-width:1247px)]:pointer-fine:[&_.page-header]:py-1.5 [@container_artifacts_(max-width:1247px)]:pointer-fine:[&_.page-actions]:contents [@container_artifacts_(max-width:1247px)]:pointer-fine:[&_.artifact-search]:order-1 [@container_artifacts_(max-width:1247px)]:pointer-fine:[&_.artifact-search]:flex-[1_1_100%] [@container_artifacts_(max-width:1119px)]:pointer-coarse:[&_.page-header]:h-auto [@container_artifacts_(max-width:1119px)]:pointer-coarse:[&_.page-header]:flex-wrap [@container_artifacts_(max-width:1119px)]:pointer-coarse:[&_.page-header]:py-1.5 [@container_artifacts_(max-width:1119px)]:pointer-coarse:[&_.page-actions]:contents [@container_artifacts_(max-width:1119px)]:pointer-coarse:[&_.artifact-search]:order-1 [@container_artifacts_(max-width:1119px)]:pointer-coarse:[&_.artifact-search]:flex-[1_1_100%]' : ''}`}>
    <title>{`${name} · neenmachine`}</title>
    <PageHeader title={name} focusable={pending}>
      {actions ?? <>
        {shape === 'tasks' && <div className="tasks-views skeleton-actions [&>i]:flex-[1_1_9ch]" aria-hidden="true"><i /><i /><i /></div>}
        {shape === 'finder' && <div className="artifact-search skeleton-actions" aria-hidden="true"><i /></div>}
        <div className="skeleton-actions" aria-hidden="true"><i /></div>
      </>}
    </PageHeader>
    {shape === 'chat' && <div className="filter-bar skeleton-filters flex shrink-0 flex-wrap items-center gap-1.5 border-b border-solid border-line-soft px-gutter py-2 [&>i]:h-control [&>i]:w-[min(12ch,20vw)] [&>i]:bg-line-soft" aria-hidden="true"><i /><i /><i /></div>}
    {error}
    <SkeletonBody shape={shape} search={search} status={status} />
  </main>
}
