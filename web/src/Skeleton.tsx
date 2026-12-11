import { type ReactNode, useLayoutEffect, useRef } from 'react'
import { focusLanding, PageHeader, useFinderColumns } from './ui'

export type Shape = 'home' | 'list-detail' | 'finder' | 'chat' | 'tasks' | 'trash'

const eight = Array.from({ length: 8 }, (_, index) => index)

export function SkeletonDetail({ className = '' }: { className?: string }) {
  return <div className={`skeleton-detail ${className}`} aria-hidden="true">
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
    <div className="skeleton-body" data-shape={body.shape} data-layout={body.layout} aria-hidden="true">
      {shape === 'tasks' && <div className="filter-bar skeleton-filters"><i /><i /><i /><i /></div>}
      {shape === 'home' && <div className="list-note skeleton-summary"><i /></div>}
      <div className={`skeleton-layout${body.detail ? ' with-detail' : ''}`}>
        <div className="skeleton-list">
          {body.grouped && <div className="group-label"><i /></div>}
          {eight.map((i) => <div className="skeleton-row" key={i}><i /><i /><i /><i /></div>)}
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
  // The pending skeleton hides the page it replaces (skeleton.css). Focus held in that page, or lost to the body (a
  // palette pick), moves to this heading; the shell moves it on to the new page's heading at commit. Focus in the shell
  // stays put.
  useLayoutEffect(() => {
    const skeleton = main.current!
    const held = document.activeElement
    if (!pending || !held || skeleton.contains(held) || (held !== document.body && !skeleton.parentElement!.contains(held))) return
    focusLanding(skeleton.querySelector('h1')!)
  }, [pending])
  return <main ref={main} className={`skeleton-page${pending ? ' route-pending' : ''}${shape === 'tasks' ? ' tasks [.content>&]:flex [.content>&]:h-full [.content>&]:max-w-none [.content>&]:flex-col [.content>&]:p-0' : shape === 'finder' ? ' artifacts' : ''}`}>
    <title>{`${name} · neenmachine`}</title>
    <PageHeader title={name} focusable={pending}>
      {actions ?? <>
        {shape === 'tasks' && <div className="tasks-views skeleton-actions flex gap-0.5" aria-hidden="true"><i /><i /><i /></div>}
        {shape === 'finder' && <div className="artifact-search skeleton-actions" aria-hidden="true"><i /></div>}
        <div className="skeleton-actions" aria-hidden="true"><i /></div>
      </>}
    </PageHeader>
    {shape === 'chat' && <div className="filter-bar skeleton-filters" aria-hidden="true"><i /><i /><i /></div>}
    {error}
    <SkeletonBody shape={shape} search={search} status={status} />
  </main>
}
