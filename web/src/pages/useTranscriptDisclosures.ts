// NM-254: the one owner of the transcript's disclosures. A live row becomes a committed row, a reply splits a live group,
// and older rows join the first group: each can give a disclosure a new node. So openness, focus, and the focused row's
// place in the view are kept by stable disclosure ids, not by nodes:
//   group: its member call ids (open while any member is marked), step: `step:<call_id>`,
//   full output: `full:<call_id>`, a code block in it: `full:<call_id>:<part>`.
// Every disclosure starts closed. Each focusable node carries its id in `data-disclosure`.
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type RefObject } from 'react'

export type Disclosures = {
  isOpen: (id: string) => boolean
  setOpen: (id: string, open: boolean) => void
  // A group is open while any member is marked, so it stays open when a commit splits it or older rows join it.
  groupOpen: (members: readonly string[]) => boolean
  setGroupOpen: (members: readonly string[], open: boolean) => void
}
// Keeps the focused row where it is in the view. After the list changes size, `settle` moves the view back by however far
// the row moved (`keep`; not when the view follows the bottom) and takes its place again. `scrolled` moves the place with
// the reader's scroll only: a layout change that lands before the next resize is still the row moving.
export type FocusAnchor = { settle: (box: HTMLElement, keep: boolean) => void; scrolled: (box: HTMLElement) => void }

export const disclosureId = {
  group: (members: readonly string[]) => `group:${members.join(' ')}`,
  step: (callId: string) => `step:${callId}`,
  full: (callId: string) => `full:${callId}`,
  code: (callId: string, part: string) => `full:${callId}:${part}`,
}
const mark = (member: string) => `group:${member}`

// Where focus goes back to, best first: the focused disclosure, then each disclosure that holds it (a code block's full
// output, its step, its group).
function chain(target: HTMLElement) {
  const ids = [target.closest<HTMLElement>('[data-disclosure]')?.dataset.disclosure]
  for (let details = target.closest('details'); details; details = details.parentElement!.closest('details')) {
    ids.push(details.querySelector<HTMLElement>(':scope > summary')?.dataset.disclosure)
  }
  return [...new Set(ids.filter((id) => id !== undefined))]
}
// A group is found by its first member then: a split or an older row gives it other members.
function find(list: HTMLElement, ids: readonly string[]) {
  const nodes = [...list.querySelectorAll<HTMLElement>('[data-disclosure]')]
  const members = (id: string) => id.startsWith('group:') ? id.slice('group:'.length).split(' ') : undefined
  for (const id of ids) {
    const first = members(id)?.[0]
    const node = nodes.find((el) => first ? members(el.dataset.disclosure!)?.includes(first) : el.dataset.disclosure === id)
    if (node) return node.matches('summary, [tabindex]') ? node : node.querySelector<HTMLElement>('[tabindex="0"]') ?? undefined
  }
}

const top = (el: Element, box: HTMLElement) => el.getBoundingClientRect().top - box.getBoundingClientRect().top

// `list` is the transcript's list, rendered while `shown`; its parent is the scroller.
export function useTranscriptDisclosures(groups: readonly (readonly string[])[], list: RefObject<HTMLOListElement | null>, shown: boolean) {
  const [open, setOpenIds] = useState<ReadonlySet<string>>(() => new Set())
  const change = useCallback((ids: readonly string[], value: boolean) => setOpenIds((current) => {
    const changed = ids.filter((id) => current.has(id) !== value)
    if (!changed.length) return current
    const next = new Set(current)
    for (const id of changed) {
      if (value) next.add(id)
      else next.delete(id)
    }
    return next
  }), [])
  const disclosures = useMemo<Disclosures>(() => ({
    isOpen: (id) => open.has(id),
    setOpen: (id, value) => change([id], value),
    groupOpen: (members) => members.some((member) => open.has(mark(member))),
    setGroupOpen: (members, value) => change(members.map(mark), value),
  }), [open, change])

  // A step that joins an open group (a later live call, an older row) belongs to it.
  const joining = groups.filter((members) => members.some((member) => open.has(mark(member))))
    .flatMap((members) => members.filter((member) => !open.has(mark(member))).map(mark))
  useEffect(() => { if (joining.length) change(joining, true) })

  // The focused disclosure: its id, its node, and where its top should be in the view at the view's scroll position.
  const focus = useRef<{ ids: string[]; node: HTMLElement; top: number; scroll: number }>(undefined)
  const restoring = useRef(false)
  useEffect(() => {
    const rows = list.current
    if (!rows) return
    const box = rows.parentElement!
    const focusin = (event: FocusEvent) => {
      const target = event.target as HTMLElement
      // A restored focus keeps what it stands for and the place it had: the next resize moves the view back to it.
      if (restoring.current && focus.current) focus.current.node = target
      else {
        const ids = chain(target)
        focus.current = ids.length ? { ids, node: target, top: top(target, box), scroll: box.scrollTop } : undefined
      }
    }
    // Focus that leaves the list while its node stays is the reader moving on; a removed node is a row swap.
    const focusout = (event: FocusEvent) => {
      const target = event.target as HTMLElement
      queueMicrotask(() => {
        if (focus.current?.node === target && target.isConnected && !rows.contains(document.activeElement)) focus.current = undefined
      })
    }
    rows.addEventListener('focusin', focusin)
    rows.addEventListener('focusout', focusout)
    return () => {
      rows.removeEventListener('focusin', focusin)
      rows.removeEventListener('focusout', focusout)
    }
  }, [list, shown])

  // After each commit: a focused disclosure whose node was replaced gets focus back on its new node.
  useLayoutEffect(() => {
    const rows = list.current
    const last = focus.current
    if (!rows || !last || last.node.isConnected) return
    const active = document.activeElement
    if (active && active !== document.body && active.isConnected) return
    const node = find(rows, last.ids)
    if (!node) return
    restoring.current = true
    try { node.focus({ preventScroll: true }) } finally { restoring.current = false }
  })

  const anchor = useMemo<FocusAnchor>(() => ({
    settle: (box, keep) => {
      const last = focus.current
      if (!last || document.activeElement !== last.node) return
      const delta = top(last.node, box) - last.top
      if (keep && Math.abs(delta) >= 1) box.scrollTop += delta
      Object.assign(last, { top: top(last.node, box), scroll: box.scrollTop })
    },
    scrolled: (box) => {
      const last = focus.current
      if (!last) return
      last.top -= box.scrollTop - last.scroll
      last.scroll = box.scrollTop
    },
  }), [])

  return { disclosures, anchor }
}
