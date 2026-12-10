import { useLayoutEffect, useRef, useState } from 'react'
import { bridgeId, bridgeTime, exactKeys, maxBridgeMedia, plainObject, type NoteAnchor, type PageProgress, type PublishedPage } from './pagesApi'
import { usePageState } from './pagesQuery'

// nm-bridge: a kit page (web/kit/v1/nm-page.js) reports its video times and current section, so the reader can resume it.
// Exactly two page→app messages, and one app→page restore that travels in the frame URL's fragment, never by postMessage:
//   page→app  { nm: 1, n: NONCE, type: 'media', id, t }  { nm: 1, n: NONCE, type: 'section', id }  (id null: above the first section)
//   app→page  `#nm1.<NONCE>[.<base64url JSON progress>]`, read only by the first document the frame loads.
export type BridgeMessage = { type: 'media'; id: string; t: number } | { type: 'section'; id: string | null }

export function parseBridgeMessage(data: unknown, nonce: string): BridgeMessage | null {
  if (!plainObject(data) || data.nm !== 1 || data.n !== nonce) return null
  if (data.type === 'media' && exactKeys(data, ['nm', 'n', 'type', 'id', 't']) && bridgeId(data.id) && bridgeTime(data.t)) return { type: 'media', id: data.id, t: data.t }
  if (data.type === 'section' && exactKeys(data, ['nm', 'n', 'type', 'id']) && (data.id === null || bridgeId(data.id))) return { type: 'section', id: data.id }
  return null
}

// Ids and numbers only, so the JSON is ASCII and btoa takes it as is.
const base64url = (text: string) => btoa(text).replaceAll('+', '-').replaceAll('/', '_').replace(/=+$/, '')

export const restoreFragment = (nonce: string, progress: PageProgress | null) =>
  `#nm1.${nonce}${progress ? `.${base64url(JSON.stringify(progress))}` : ''}`

// Store a video's time (one decimal), as the newest id: at the cap the id reported longest ago goes, so stale ids
// (a video renamed by a replace) never block new ones. False when nothing changed.
export function remember(media: Map<string, number>, id: string, t: number) {
  const time = Math.round(t * 10) / 10
  if (media.get(id) === time) return false
  media.delete(id)
  media.set(id, time)
  if (media.size > maxBridgeMedia) media.delete(media.keys().next().value!)
  return true
}

// The page whose progress write waits or runs in the page-state scope: at most one per page, so done and opened never
// queue behind progress, and a newer value waits in its open (latest wins) until that write settles.
const writing = new Set<string>()
const unsaved = new Map<string, PageProgress>()

// One open of a page in the reader (one frame mount). The bridge lives while the frame shows the document the reader
// opened: its first `load`. A second load (the page navigated, or reloaded itself) or a flood stops it for this open.
// Every write goes to the page this open was made for; a message never names a page.
// The server gets the progress at most every 10 s and on leave. Until it has the newest value, that value waits in
// `unsaved`, and the next open of the page (reload page, or back and in again) restores from it: the pages list can be
// read again meanwhile and hold only what the server had.
export function useBridge(page: PublishedPage) {
  const { mutateAsync } = usePageState()
  const [open] = useState(() => {
    const nonce = base64url(String.fromCharCode(...crypto.getRandomValues(new Uint8Array(16))))
    const progress = unsaved.get(page.id) ?? page.progress
    return { nonce, page, progress, src: page.url + restoreFragment(nonce, progress) }
  })
  const frameRef = useRef<HTMLIFrameElement>(null)
  const loaded = useRef(() => {})
  // Where the reader is now in this open: its section and newest video time. Nothing once the bridge stopped.
  const position = useRef((): NoteAnchor => ({ section: null, media: null }))
  const [here] = useState(() => () => position.current())

  // A layout effect: the listener is in place before the inserted frame can deliver any message.
  useLayoutEffect(() => {
    // The baseline is what this open restored: nothing is written until the page reports a change.
    const { nonce, page } = open
    const media = new Map(Object.entries(open.progress?.media ?? {}))
    let section = open.progress?.section ?? null
    let alive = true, loads = 0, second = 0, count = 0, dirty = false, urgent = false
    const progress = () => ({ media: Object.fromEntries(media), section })

    const send = () => {
      if (!dirty || writing.has(page.id)) return
      dirty = urgent = false
      writing.add(page.id)
      const value = progress()
      unsaved.set(page.id, value)
      mutateAsync({ page, change: { progress: value } })
        .then(() => { if (unsaved.get(page.id) === value) unsaved.delete(page.id) }, () => { dirty = true })
        .finally(() => { writing.delete(page.id); if (urgent) send() })
    }
    const flush = () => { urgent = true; send() }
    const onHidden = () => { if (document.visibilityState === 'hidden') flush() }
    const stop = () => { alive = false; window.removeEventListener('message', onMessage) }
    position.current = () => {
      const newest = [...media].at(-1)
      return alive ? { section, media: newest ? { id: newest[0], t: newest[1] } : null } : { section: null, media: null }
    }
    function onMessage(event: MessageEvent) {
      if (!alive || event.source !== frameRef.current?.contentWindow || event.origin !== 'null') return
      const now = performance.now()
      if (now - second >= 1000) { second = now; count = 0 }
      if (++count > 20) return stop()
      const message = parseBridgeMessage(event.data, nonce)
      if (!message) return
      if (message.type === 'section') {
        if (section === message.id) return
        section = message.id
      } else if (!remember(media, message.id, message.t)) return
      dirty = true
      unsaved.set(page.id, progress())
    }
    // The fail-closed step: once the reader has seen a second frame load, every later message is dropped.
    loaded.current = () => { if (++loads > 1) stop() }
    window.addEventListener('message', onMessage)
    window.addEventListener('pagehide', flush)
    document.addEventListener('visibilitychange', onHidden)
    const tick = window.setInterval(send, 10_000)
    return () => {
      stop()
      window.clearInterval(tick)
      window.removeEventListener('pagehide', flush)
      document.removeEventListener('visibilitychange', onHidden)
      flush()
    }
  }, [open, mutateAsync])

  return { src: open.src, frameRef, onLoad: () => loaded.current(), here }
}
