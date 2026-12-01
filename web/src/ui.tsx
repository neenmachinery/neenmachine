import { type ReactNode, useEffect, useId, useRef, useState } from 'react'
import { paths } from './AppShell'

// Small 16px line icons for the artifacts pages: file kinds, folders and the header actions.
const glyphs: Record<string, string> = {
  folder: paths.artifacts,
  'folder-plus': 'M1.75 4.25v8.5h12.5v-7H8l-1.5-1.5ZM8 7.5v3.5M6.25 9.25h3.5',
  file: 'M4 1.75h5l3 3v9.5H4ZM9 1.75v3h3',
  text: 'M4 1.75h5l3 3v9.5H4ZM9 1.75v3h3M6 8.5h4M6 11h4',
  image: 'M2.25 2.75h11.5v10.5H2.25ZM2.25 11l3.5-3.5 3 3 2-2 3 3M10.5 5.75h.01',
  audio: 'M3 6.5v3M5.5 4.5v7M8 2.5v11M10.5 5v6M13 7v2',
  video: 'M1.75 3.75h9v8.5h-9ZM10.75 7l3.5-2v6l-3.5-2',
  table: 'M2.25 2.75h11.5v10.5H2.25ZM2.25 6.25h11.5M2.25 9.75h11.5M6.5 6.25v7',
  code: 'M5.5 4.5 2 8l3.5 3.5M10.5 4.5 14 8l-3.5 3.5',
  chevron: 'M6 3.5 10.5 8 6 12.5',
  up: 'M8 13V3M4 7l4-4 4 4',
  upload: 'M8 10.5V2.5M4.5 6 8 2.5 11.5 6M2.5 10.5v3h11v-3',
  terminal: 'M2.25 2.75h11.5v10.5H2.25ZM4.75 6l2 2-2 2M8.5 10.5h3',
  more: 'M3.5 8h.01M8 8h.01M12.5 8h.01',
  move: 'M1.75 4.25v8.5h12.5v-7H8l-1.5-1.5ZM6 9.25h4M8.5 7.5l1.75 1.75L8.5 11',
}
const kindGlyph: Record<string, string> = { image: 'image', audio: 'audio', video: 'video', pdf: 'text', text: 'text', markdown: 'text', json: 'code', csv: 'table' }

export function Glyph({ name }: { name: string }) {
  const d = glyphs[name] ?? glyphs[kindGlyph[name] ?? 'file']
  return (
    <svg className={`glyph file-glyph ${name === 'folder' ? 'folder' : ''}`} viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">
      <path d={d} fill="none" stroke="currentColor" strokeWidth={name === 'more' ? 2.25 : 1.5} strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  )
}

// A button that opens a small popover under it. Escape or a click outside closes it; focus moves in on open
// and back to the button when escape or `close` closes it (`close(false)` when the caller moves focus itself).
export function Menu({ label, icon, text, children }: { label: string; icon?: string; text?: ReactNode; children: (close: (refocus?: boolean) => void) => ReactNode }) {
  const [open, setOpen] = useState(false)
  const anchor = useRef<HTMLSpanElement>(null)
  const button = useRef<HTMLButtonElement>(null)
  const pop = useRef<HTMLDivElement>(null)
  const id = useId()

  useEffect(() => {
    if (!open) return
    pop.current?.querySelector<HTMLElement>('input, button, a, pre')?.focus()
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented) return
      event.preventDefault()
      setOpen(false)
      button.current?.focus()
    }
    const onPointerDown = (event: PointerEvent) => {
      if (!anchor.current?.contains(event.target as Node)) setOpen(false)
    }
    // Capture: escape closes the menu before the panel around it sees the key and closes too.
    window.addEventListener('keydown', onKeyDown, true)
    window.addEventListener('pointerdown', onPointerDown)
    return () => {
      window.removeEventListener('keydown', onKeyDown, true)
      window.removeEventListener('pointerdown', onPointerDown)
    }
  }, [open])

  return (
    <span ref={anchor} className="menu-anchor">
      <button ref={button} type="button" className={text ? 'button' : 'icon-button'} aria-label={text ? undefined : label} title={label}
        aria-expanded={open} aria-controls={open ? id : undefined} onClick={() => setOpen(!open)}>
        {icon && <Glyph name={icon} />}{text && <span className="label">{text}</span>}
      </button>
      {open && <div ref={pop} id={id} className="menu" role="dialog" aria-label={label}>{children((refocus = true) => {
        setOpen(false)
        if (refocus) button.current?.focus()
      })}</div>}
    </span>
  )
}
