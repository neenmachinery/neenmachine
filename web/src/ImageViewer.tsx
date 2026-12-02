import { type PointerEvent as ReactPointerEvent, type KeyboardEvent as ReactKeyboardEvent, useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { type Artifact, list } from './pages/artifactsApi'

// A full-screen viewer over the whole app: a modal <dialog>, so the page behind is inert and
// focus stays inside; closing it returns focus to the preview that opened it.
// Images: fit to the screen; click, +/-, ctrl/cmd+wheel or a pinch zooms; drag pans when zoomed;
// 0 fits again; left/right (or a swipe) go to the previous/next image in the file's folder (not with `alone`).
// Videos: the same overlay with a native player.
// The open state is not in the URL: the list keeps `?id=` for its selection, and the viewer's
// next/previous should not flood the history. Escape, the close button or the backdrop close it.

type View = { scale: number; x: number; y: number }
type Point = { x: number; y: number }
const fit: View = { scale: 1, x: 0, y: 0 }
const maxScale = 8
// The API's page cap: the folder is listed in pages this size, the next one when the viewer nears the end.
const folderPage = 200

const icons = {
  close: 'M4 4l8 8M12 4l-8 8',
  minus: 'M3.5 8h9',
  plus: 'M3.5 8h9M8 3.5v9',
  download: 'M8 2.5v8M4.5 7 8 10.5 11.5 7M2.5 13.5h11',
  previous: 'M10 3.5 5.5 8 10 12.5',
  next: 'M6 3.5 10.5 8 6 12.5',
  expand: 'M9.5 2.5h4v4M13.5 2.5 9 7M6.5 13.5h-4v-4M2.5 13.5 7 9',
}
function Svg({ name }: { name: keyof typeof icons }) {
  return (
    <svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">
      <path d={icons[name]} fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  )
}

// The image preview in the panel, full page and phone sheet: a click opens it in the viewer.
export function ImagePreview({ artifact, alone, onError }: { artifact: Artifact; alone?: boolean; onError: () => void }) {
  const [open, setOpen] = useState(false)
  const opener = useRef<HTMLButtonElement>(null)
  return (
    <>
      <button ref={opener} type="button" className="preview-open" aria-label={`view ${artifact.name} larger`} title="view larger" onClick={() => setOpen(true)}>
        <img src={artifact.raw_url} alt={artifact.name} onError={onError} />
      </button>
      {open && <Viewer artifact={artifact} alone={alone} onClose={() => { setOpen(false); opener.current?.focus() }} />}
    </>
  )
}

// The inline player plus "open larger"; the large player starts where the small one was.
export function VideoPreview({ artifact, onError }: { artifact: Artifact; onError: () => void }) {
  const [start, setStart] = useState<number | null>(null)
  const video = useRef<HTMLVideoElement>(null)
  const opener = useRef<HTMLButtonElement>(null)
  return (
    <>
      <video ref={video} src={artifact.raw_url} controls preload="metadata" playsInline onError={onError} />
      <button ref={opener} type="button" className="button ghost preview-larger" onClick={() => {
        video.current?.pause()
        setStart(video.current?.currentTime ?? 0)
      }}><Svg name="expand" />open larger</button>
      {start !== null && <Viewer artifact={artifact} start={start} onClose={() => { setStart(null); opener.current?.focus() }} />}
    </>
  )
}

// The opened image's folder for next/previous, in list order: the next page until the opened image is listed,
// then one more each time the viewer is within two images of the end. Until the opened image is listed, only it
// is shown. `go` moves by a step, or holds the step until the images it needs are listed; `onMove` runs on each move.
// shortcut: offset paging over a live folder, so an upload or delete elsewhere between pages can repeat or skip one image; page by cursor if that bites.
function useFolderImages(artifact: Artifact, alone: boolean, onMove: () => void) {
  // The images listed so far and where the next page starts; null before the first page.
  const [listed, setListed] = useState<{ images: Artifact[]; offset: number; total: number } | null>(null)
  // Steps from the opened image.
  const [shift, setShift] = useState(0)
  // An arrow pressed before the images it needs were listed; it runs once they are.
  const queued = useRef(0)
  const at = listed?.images.findIndex(({ id }) => id === artifact.id) ?? -1
  const images = at >= 0 ? listed!.images : [artifact]
  const index = at >= 0 ? at + shift : 0
  // More files to list; they may or may not be images.
  const more = !alone && artifact.kind === 'image' && (!listed || listed.offset < listed.total)

  const wanted = more && (at < 0 || index >= images.length - 2)
  useEffect(() => {
    if (!wanted) return
    const offset = listed?.offset ?? 0
    const controller = new AbortController()
    list(artifact.folder_id ?? '', '', false, offset, folderPage, controller.signal)
      .then((found) => setListed((from) => ({
        images: [...from?.images ?? [], ...found?.items.filter(({ kind }) => kind === 'image') ?? []],
        // A gone folder or an empty page ends the listing.
        offset: offset + (found?.items.length || Infinity),
        total: found?.total ?? 0,
      })))
      // Without the folder, the viewer keeps what it has; the listing stops.
      .catch(() => controller.signal.aborted || setListed((from) => ({ images: from?.images ?? [], offset: 0, total: 0 })))
    return () => controller.abort()
  }, [wanted, listed, artifact.id, artifact.folder_id])

  const go = (step: number) => {
    // A new arrow replaces a held one, so a held → cannot undo a later ←.
    queued.current = 0
    const next = index + step
    if (more && (at < 0 || next >= images.length)) {
      queued.current = step
      return
    }
    if (next < 0 || next >= images.length) return
    setShift(next - Math.max(at, 0))
    onMove()
  }
  // Run a held arrow once its image is listed, or drop it when the folder has no more.
  useEffect(() => {
    const step = queued.current
    if (step && !(more && (at < 0 || index + step >= images.length))) go(step)
  })
  return { images, index, more, go }
}

function Viewer({ artifact, alone = false, start = 0, onClose }: { artifact: Artifact; alone?: boolean; start?: number; onClose: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null)
  const stage = useRef<HTMLDivElement>(null)
  const media = useRef<HTMLImageElement>(null)
  const isImage = artifact.kind === 'image'
  const [view, setView] = useState(fit)
  const [state, setState] = useState<'loading' | 'loaded' | 'error'>('loading')
  const { images, index, more, go } = useFolderImages(artifact, alone, () => {
    setView(fit)
    setState('loading')
  })
  const current = images[index] ?? artifact

  useEffect(() => {
    dialog.current?.showModal()
    // The dialog itself, not its first button: no focus ring on open (WebKit draws one after a tap); Tab reaches the buttons.
    dialog.current?.focus()
  }, [])

  // The point under the pointer, from the stage's center (the image's resting center).
  const point = (event: { clientX: number; clientY: number }): Point => {
    const box = stage.current!.getBoundingClientRect()
    return { x: event.clientX - box.left - box.width / 2, y: event.clientY - box.top - box.height / 2 }
  }
  // Keep the zoomed image covering the stage: no empty band on a side that is larger than the screen.
  const bound = (next: View): View => {
    const image = media.current, box = stage.current
    if (!image || !box || next.scale <= 1) return fit
    const limit = (size: number, room: number) => Math.max(0, (size * next.scale - room) / 2)
    const x = limit(image.offsetWidth, box.clientWidth), y = limit(image.offsetHeight, box.clientHeight)
    return { scale: next.scale, x: Math.min(x, Math.max(-x, next.x)), y: Math.min(y, Math.max(-y, next.y)) }
  }
  // The largest zoom: 8x fit, or more if that is needed to reach the image's own pixels.
  const most = () => {
    const image = media.current
    return Math.max(maxScale, image?.naturalWidth ? image.naturalWidth / image.offsetWidth : 0)
  }
  // Zoom keeping the point `at` still on screen.
  const zoom = (scale: (from: number) => number, at: Point = { x: 0, y: 0 }) =>
    setView((from) => {
      const to = Math.min(most(), Math.max(1, scale(from.scale)))
      const ratio = to / from.scale
      return bound({ scale: to, x: at.x - (at.x - from.x) * ratio, y: at.y - (at.y - from.y) * ratio })
    })
  const close = () => dialog.current?.close()

  // Wheel: ctrl/cmd (and a trackpad pinch, which Chromium and Safari send as ctrl+wheel) zooms, plain wheel pans.
  // A native listener, so preventDefault keeps the page behind from scrolling or zooming.
  const latest = useRef({ zoom, bound, point })
  latest.current = { zoom, bound, point }
  useEffect(() => {
    const element = stage.current
    if (!element || !isImage) return
    const onWheel = (event: WheelEvent) => {
      event.preventDefault()
      const { zoom, bound, point } = latest.current
      if (event.ctrlKey || event.metaKey) zoom((scale) => scale * Math.exp(-event.deltaY / 100), point(event))
      else setView((from) => (from.scale > 1 ? bound({ ...from, x: from.x - event.deltaX, y: from.y - event.deltaY }) : from))
    }
    element.addEventListener('wheel', onWheel, { passive: false })
    return () => element.removeEventListener('wheel', onWheel)
  }, [isImage])

  // A resize changes the fit size: re-bound the view (and re-render the zoom label).
  useEffect(() => {
    const onResize = () => setView((from) => latest.current.bound(from))
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])

  // Drag pans, two fingers pinch, a horizontal swipe at fit goes to the next/previous image.
  // A press that barely moves is a click: on the image it zooms in or back to fit, on the backdrop it closes.
  // (Handled on pointer up, not click: the pointer capture would send the click to the stage.)
  const pointers = useRef(new Map<number, Point>())
  const gesture = useRef({ travel: 0, swipe: 0, pinch: 0, target: null as EventTarget | null })
  const distance = () => {
    const [a, b] = [...pointers.current.values()]
    return Math.hypot(a.x - b.x, a.y - b.y)
  }
  const onPointerDown = (event: ReactPointerEvent) => {
    if (event.button !== 0 || (event.target as Element).closest('button')) return
    if (pointers.current.size === 0) gesture.current = { travel: 0, swipe: 0, pinch: 0, target: event.target }
    pointers.current.set(event.pointerId, point(event))
    if (pointers.current.size === 2) gesture.current.pinch = distance()
    stage.current!.setPointerCapture(event.pointerId)
  }
  const onPointerMove = (event: ReactPointerEvent) => {
    const from = pointers.current.get(event.pointerId)
    if (!from) return
    const to = point(event)
    pointers.current.set(event.pointerId, to)
    const g = gesture.current
    g.travel += Math.abs(to.x - from.x) + Math.abs(to.y - from.y)
    if (pointers.current.size === 2) {
      const [a, b] = [...pointers.current.values()]
      const now = distance()
      const ratio = now / g.pinch
      g.pinch = now
      zoom((scale) => scale * ratio, { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 })
    } else if (view.scale > 1) {
      stage.current!.dataset.dragging = ''
      setView((v) => bound({ ...v, x: v.x + to.x - from.x, y: v.y + to.y - from.y }))
    } else g.swipe += to.x - from.x
  }
  const onPointerUp = (event: ReactPointerEvent) => {
    if (!pointers.current.delete(event.pointerId)) return
    delete stage.current!.dataset.dragging
    if (pointers.current.size > 0 || event.type === 'pointercancel') return
    const { swipe, travel, target } = gesture.current
    if (travel <= 6) {
      if (target === media.current) {
        if (view.scale > 1) setView(fit)
        else zoom(() => 2.5, point(event))
      } else if (target === stage.current) close()
    } else if (event.pointerType === 'touch' && Math.abs(swipe) > 60 && Math.abs(swipe) > travel * .6) go(swipe < 0 ? 1 : -1)
  }

  const onKeyDown = (event: ReactKeyboardEvent) => {
    // The page's own shortcuts (list j/k, enter, escape) must not act behind the modal.
    event.stopPropagation()
    if (event.metaKey || event.ctrlKey || event.altKey) return
    const actions: Record<string, () => void> = isImage ? {
      Escape: close,
      ArrowLeft: () => go(-1),
      ArrowRight: () => go(1),
      '+': () => zoom((scale) => scale * 1.5),
      '=': () => zoom((scale) => scale * 1.5),
      '-': () => zoom((scale) => scale / 1.5),
      '0': () => setView(fit),
    } : { Escape: close }
    const action = actions[event.key]
    if (!action) return
    event.preventDefault()
    action()
  }

  // Once the shown image has loaded, warm the cache with its neighbours so next/previous is instant.
  useEffect(() => {
    if (state !== 'loaded') return
    for (const neighbour of [images[index + 1], images[index - 1]]) if (neighbour) new Image().src = neighbour.raw_url
  }, [state, images, index])

  // Zoom shown against the image's own pixels, as Preview and Linear do.
  const image = media.current
  const actual = state === 'loaded' && image?.naturalWidth ? view.scale * image.offsetWidth / image.naturalWidth : null
  const many = images.length > 1

  return createPortal(
    <dialog ref={dialog} className="viewer" tabIndex={-1} aria-label={current.name} onClose={onClose} onKeyDown={onKeyDown}>
      <div className="viewer-bar">
        <span className="viewer-name" title={current.name}>{current.name}</span>
        {many && <span className="viewer-count">{index + 1} of {images.length}{more ? '+' : ''}</span>}
        <span className="viewer-tools">
          {state === 'loading' && isImage && <span className="viewer-status" role="status">loading…</span>}
          {isImage && (
            // Phones pinch to zoom: the zoom buttons hide there, so the name has room.
            <span className="viewer-zoom-tools">
              <button type="button" className="viewer-button" aria-label="zoom out" title="zoom out (-)" disabled={view.scale <= 1} onClick={() => zoom((scale) => scale / 1.5)}><Svg name="minus" /></button>
              <button type="button" className="viewer-button viewer-zoom" aria-label="fit to screen" title="fit to screen (0)" onClick={() => setView(fit)}>
                {actual === null ? 'fit' : `${Math.round(actual * 100)}%`}
              </button>
              <button type="button" className="viewer-button" aria-label="zoom in" title="zoom in (+)" disabled={view.scale >= most()} onClick={() => zoom((scale) => scale * 1.5)}><Svg name="plus" /></button>
            </span>
          )}
          <a className="viewer-button" href={current.download_url} download={current.name} aria-label="download" title="download"><Svg name="download" /></a>
          <button type="button" className="viewer-button" aria-label="close" title="close (esc)" onClick={close}><Svg name="close" /></button>
        </span>
      </div>
      <div ref={stage} className={isImage ? 'viewer-stage image' : 'viewer-stage'}
        {...(isImage ? { onPointerDown, onPointerMove, onPointerUp, onPointerCancel: onPointerUp } : { onClick: (event) => event.target === stage.current && close() })}>
        {!isImage ? <video src={`${artifact.raw_url}#t=${start}`} controls autoPlay playsInline />
          : state === 'error' ? <p className="viewer-error" role="alert">cannot load this image. download it to open it.</p>
          : <img key={current.id} ref={media} src={current.raw_url} alt={current.name} draggable={false}
            className={view.scale > 1 ? 'zoomed' : undefined}
            style={{ transform: `translate(${view.x}px, ${view.y}px) scale(${view.scale})` }}
            onLoad={() => setState('loaded')} onError={() => setState('error')} />}
        {many && (
          <>
            <button type="button" className="viewer-nav previous" aria-label="previous image" title="previous (←)" disabled={index === 0} onClick={() => go(-1)}><Svg name="previous" /></button>
            <button type="button" className="viewer-nav next" aria-label="next image" title="next (→)" disabled={index === images.length - 1 && !more} onClick={() => go(1)}><Svg name="next" /></button>
          </>
        )}
      </div>
    </dialog>,
    document.body,
  )
}
