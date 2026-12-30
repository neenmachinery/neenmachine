// NM-254: the one owner of the transcript's disclosures and of where the view rests. A live row becomes a committed row,
// a reply splits a live group, and older rows join the first group: each can give a disclosure a new node. So openness and
// focus are kept by stable disclosure ids, not by nodes. A step is a tool call or a reasoning block; its id is its row id,
// the same live and committed (a call's id from its zeta call, a reasoning block's from its turn and ordinal):
//   group: its member step ids (open while any member is marked), step: `step:<id>`,
//   a code block or reasoning body inside a step: `full:<id>:<part>`.
// Every disclosure starts closed. Each focusable node carries its id in `data-disclosure`.
//
// The view's place, one rule (`settle`): it pins to the bottom only when the transcript content changes (`content`: new rows
// or streamed reply and reasoning text; `rendered`: a reply's parsed body, which lands after its text) or the scroll box itself resizes (composer,
// dock, window), each while the view was at the bottom. Every other change in size (a toggle, a step detail that loads, a
// live result line in a row) never pins: the anchor keeps its top. The anchor is the focused element while it is in the
// view, else the first row in the view.
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type UIEvent } from 'react'

export type Disclosures = {
  isOpen: (id: string) => boolean
  setOpen: (id: string, open: boolean) => void
  // A group is open while any member is marked, so it stays open when a commit splits it or older rows join it.
  groupOpen: (members: readonly string[]) => boolean
  setGroupOpen: (members: readonly string[], open: boolean) => void
}

export const disclosureId = {
  group: (members: readonly string[]) => `group:${members.join(' ')}`,
  step: (callId: string) => `step:${callId}`,
  code: (callId: string, part: string) => `full:${callId}:${part}`,
}
const memberMark = (member: string) => `group:${member}`

// Where focus goes back to, best first: the focused disclosure, then each disclosure that holds it (a code block or
// reasoning body, its step, its group).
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
    const focusable = node?.matches('summary, [tabindex]') ? node : node?.querySelector<HTMLElement>('[tabindex="0"]')
    if (focusable) return focusable
  }
}

// An anchor: a node, how to find its row again when the node is replaced, and its top and height in the view.
type Mark = { node: HTMLElement; disclosure?: string; row?: string; top: number; height: number }
type Place = { focus?: Mark; row?: Mark; scroll: number }
const followDistance = 48

function mark(node: HTMLElement, box: HTMLElement): Mark {
  const rect = node.getBoundingClientRect()
  return { node, disclosure: node.querySelector<HTMLElement>(':scope > details > summary')?.dataset.disclosure, row: node.dataset.row,
    top: rect.top - box.getBoundingClientRect().top, height: rect.height }
}
const outside = (at: Mark, box: HTMLElement) => at.top >= box.clientHeight || at.top + at.height <= 0
// The first row in the view: a row that starts in it, or a step that does inside the row that covers its top.
function firstRow(box: HTMLElement, list: HTMLElement) {
  for (const row of list.children) {
    const at = mark(row as HTMLElement, box)
    if (at.top + at.height <= 0) continue
    if (at.top >= 0) return at
    for (const step of row.querySelectorAll<HTMLElement>(':scope li.agent-step')) {
      const inner = mark(step, box)
      if (inner.top >= box.clientHeight) break
      if (inner.top >= 0) return inner
    }
    return at
  }
}
function measure(box: HTMLElement, list: HTMLElement): Place {
  const active = document.activeElement
  const focus = active instanceof HTMLElement && list.contains(active) ? mark(active, box) : undefined
  return { focus, row: firstRow(box, list), scroll: box.scrollTop }
}
// The anchor's node now: the focused node while it was in the view (a restored focus is its new node), else the row,
// found again by its id.
function anchorNode(place: Place, box: HTMLElement, list: HTMLElement) {
  const focused = place.focus && !outside(place.focus, box) && (place.focus.node.isConnected ? place.focus.node : document.activeElement)
  if (focused instanceof HTMLElement && focused === document.activeElement && list.contains(focused)) return { at: place.focus!, node: focused }
  const row = place.row
  if (!row) return
  const node = row.node.isConnected ? row.node
    : row.disclosure ? find(list, [row.disclosure])?.closest('li')
    : row.row ? list.querySelector<HTMLElement>(`[data-row="${CSS.escape(row.row)}"]`) : undefined
  return node ? { at: row, node } : undefined
}

// `content` changes when rows arrive or streamed text grows; `live` is whether live rows are still pending. The list
// is rendered while `shown`; it carries `data-row` on each message row.
export function useTranscriptDisclosures(groups: readonly (readonly string[])[], content: string, live: boolean, shown: boolean, targetId?: string) {
  const list = useRef<HTMLOListElement>(null)
  const scroll = useRef<HTMLDivElement>(null)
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
    groupOpen: (members) => members.some((member) => open.has(memberMark(member))),
    setGroupOpen: (members, value) => change(members.map(memberMark), value),
  }), [open, change])

  // A step that joins an open group (a later live call, an older row) belongs to it.
  const joining = groups.filter((members) => members.some((member) => open.has(memberMark(member))))
    .flatMap((members) => members.filter((member) => !open.has(memberMark(member))).map(memberMark))
  useEffect(() => { if (joining.length) change(joining, true) })

  // The focused disclosure, by id and node, to give focus back when its node is replaced.
  const focus = useRef<{ ids: string[]; node: HTMLElement }>(undefined)
  const restoring = useRef(false)
  const place = useRef<Place>(undefined)
  const follow = useRef(true)
  const measuredBottom = useRef(0)
  const [showJump, setShowJump] = useState(false)

  // A focused disclosure whose node was replaced gets focus back on its new node. When no node stands for it and no live row
  // is pending, it is gone: forget it, so focus never jumps to it later.
  const pending = useRef(live)
  pending.current = live
  const restore = useCallback(() => {
    const rows = list.current
    const last = focus.current
    if (!rows || !last || last.node.isConnected) return
    const active = document.activeElement
    if (active && active !== document.body && active.isConnected) return
    const node = find(rows, last.ids)
    if (!node) {
      if (!pending.current) focus.current = undefined
      return
    }
    restoring.current = true
    try { node.focus({ preventScroll: true }) } finally { restoring.current = false }
  }, [])

  // The rule (see the top of this file). `pin`: content changed or the box resized, while the view was at the bottom.
  const settle = useCallback((pin: boolean) => {
    const box = scroll.current
    const rows = list.current
    if (!box || !rows) return
    // Focus first: the focused node is the anchor, and a replaced one is found again by its id.
    restore()
    const bottom = () => Math.max(0, box.scrollHeight - box.clientHeight)
    const anchor = !pin && place.current && anchorNode(place.current, box, rows)
    if (pin) box.scrollTop = bottom()
    else if (anchor) {
      const delta = anchor.node.getBoundingClientRect().top - box.getBoundingClientRect().top - anchor.at.top
      if (Math.abs(delta) >= 1) box.scrollTop += delta
    }
    place.current = measure(box, rows)
    measuredBottom.current = bottom()
    follow.current = measuredBottom.current - box.scrollTop <= followDistance
    setShowJump(!follow.current)
  }, [restore])

  useEffect(() => {
    const rows = list.current
    if (!rows) return
    const box = rows.parentElement!
    const focusin = (event: FocusEvent) => {
      const target = event.target as HTMLElement
      // A restored focus keeps what it stands for and the place it had.
      if (restoring.current && focus.current) focus.current.node = target
      else {
        const ids = chain(target)
        focus.current = ids.length ? { ids, node: target } : undefined
        place.current = measure(box, rows)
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
  }, [shown])

  // After each commit (or first in `settle`, which a reply's body can call from an earlier layout effect).
  useLayoutEffect(() => restore())

  const landTarget = useCallback((focusTarget: boolean) => {
    if (!targetId || !scroll.current || !list.current) return
    const box = scroll.current
    const row = list.current.querySelector<HTMLElement>('[data-search-target="true"]')
    if (!row) return
    if (focusTarget) row.focus({ preventScroll: true })
    else if (document.activeElement !== row) return
    row.scrollIntoView({ block: 'center' })
    follow.current = false
    place.current = measure(box, list.current)
    measuredBottom.current = Math.max(0, box.scrollHeight - box.clientHeight)
    setShowJump(measuredBottom.current - box.scrollTop > followDistance)
  }, [targetId])

  // After the restore above: new content pins or keeps the anchor. Parsed Markdown in the bounded search
  // context can change heights above the selected row; keep that row visible while it still owns focus.
  const rendered = useCallback(() => {
    settle(follow.current)
    landTarget(false)
  }, [settle, landTarget])
  useLayoutEffect(rendered, [content, rendered])

  useLayoutEffect(() => {
    const box = scroll.current
    if (!box || !list.current) return
    const observer = new ResizeObserver((entries) => settle(follow.current && entries.some((entry) => entry.target === box)))
    observer.observe(box)
    observer.observe(list.current)
    return () => observer.disconnect()
  }, [shown, settle])

  // A search context opens around a selected committed message after the initial transcript settle.
  useLayoutEffect(() => landTarget(true), [landTarget])

  function onScroll(event: UIEvent<HTMLDivElement>) {
    const box = event.currentTarget
    // Measure against the old bottom: growth is not a scroll away from the latest reply.
    const previous = Math.min(measuredBottom.current, box.scrollHeight - box.clientHeight)
    follow.current = previous - box.scrollTop <= followDistance
    setShowJump(!follow.current)
    // The anchors move with the reader's scroll only: a layout change that lands before the next resize is still the
    // anchor moving. A row that leaves the view gives way to the first row in it.
    const at = place.current
    if (!at || !list.current) return
    const moved = box.scrollTop - at.scroll
    at.scroll = box.scrollTop
    for (const anchor of [at.focus, at.row]) if (anchor) anchor.top -= moved
    if (!at.row || outside(at.row, box)) at.row = firstRow(box, list.current)
  }

  function jumpToBottom() {
    const box = scroll.current!
    follow.current = true
    box.focus({ preventScroll: true })
    box.scrollTop = box.scrollHeight
    setShowJump(false)
  }

  return { disclosures, list, scroll, showJump: shown && showJump, onScroll, jumpToBottom, rendered }
}
