// Every keyboard shortcut the app binds, in one table: the `?` help, the key hints (sidebar tips, palette foot,
// search box) and aria-keyshortcuts all read it, and the single-key hotkeys match against it. `keys` are
// `KeyboardEvent.key` values, each one alone a way to do `what`; `mod` adds ⌘ on a Mac, ctrl elsewhere; `meta` always uses the Meta key.
// web/test/shell.test.ts checks that bound keys have one owner: help or the blocked canvas list.
export type Shortcut = { keys: string[]; what: string; mod?: true | 'meta' }

export const shortcuts = {
  everywhere: {
    palette: { keys: ['k'], mod: true, what: 'go to a page or search' },
    search: { keys: ['/'], what: 'search this page' },
    sidebar: { keys: ['['], what: 'collapse or expand the sidebar' },
    help: { keys: ['?'], what: 'show these shortcuts' },
  },
  'finder columns': {
    step: { keys: ['ArrowDown', 'ArrowUp'], what: 'next or previous item' },
    left: { keys: ['ArrowLeft'], what: 'move toward the parent column' },
    right: { keys: ['ArrowRight'], what: 'open selected folder' },
    preview: { keys: [' '], what: 'open full preview' },
    rename: { keys: ['Enter'], what: 'rename selected folder' },
    parent: { keys: ['ArrowUp'], mod: 'meta', what: 'go to parent folder' },
    delete: { keys: ['Backspace'], mod: 'meta', what: 'move selected item to trash' },
  },
  lists: {
    step: { keys: ['j', 'k', 'ArrowDown', 'ArrowUp'], what: 'next or previous row' },
    open: { keys: ['Enter'], what: 'open the selected row' },
    close: { keys: ['Escape'], what: 'close the preview' },
  },
  artifacts: {
    up: { keys: ['Backspace'], what: 'up one folder' },
    file: { keys: ['j', 'k'], what: 'next or previous file, on a file page' },
    back: { keys: ['Escape'], what: 'back to the folder, on a file page' },
  },
  'image viewer': {
    step: { keys: ['ArrowLeft', 'ArrowRight'], what: 'previous or next image' },
    zoom: { keys: ['+', '-', '0'], what: 'zoom in, zoom out, fit' },
    close: { keys: ['Escape'], what: 'close the viewer' },
  },
  'pull request': {
    tabs: { keys: ['ArrowLeft', 'ArrowRight'], what: 'description or files, on the tabs' },
  },
  board: {
    save: { keys: ['s'], mod: true, what: 'retry saving canvas changes' },
  },
  tasks: {
    save: { keys: ['Enter'], mod: true, what: 'save the form' },
  },
  'menus and the palette': {
    move: { keys: ['ArrowDown', 'ArrowUp'], what: 'move' },
    pick: { keys: ['Enter'], what: 'pick' },
    close: { keys: ['Escape'], what: 'close' },
  },
} satisfies Record<string, Record<string, Shortcut>>

export const boardBlockedChords: readonly {
  key: string; code: string; mod?: true; shift?: boolean; alt?: true; action: string; feedback: string
}[] = [
  { key: '[', code: 'BracketLeft', mod: true, shift: false, action: 'send backward', feedback: 'layer order is fixed in this release' },
  { key: ']', code: 'BracketRight', mod: true, shift: false, action: 'bring forward', feedback: 'layer order is fixed in this release' },
  { key: '[', code: 'BracketLeft', mod: true, shift: true, action: 'send to back', feedback: 'layer order is fixed in this release' },
  { key: ']', code: 'BracketRight', mod: true, shift: true, action: 'bring to front', feedback: 'layer order is fixed in this release' },
  { key: '[', code: 'BracketLeft', mod: true, alt: true, action: 'send to back (Mac)', feedback: 'layer order is fixed in this release' },
  { key: ']', code: 'BracketRight', mod: true, alt: true, action: 'bring to front (Mac)', feedback: 'layer order is fixed in this release' },
  { key: '9', code: 'Digit9', action: 'insert image', feedback: 'images are not supported on this board' },
  { key: 'Delete', code: 'Delete', mod: true, action: 'reset canvas', feedback: 'resetting the canvas is not supported on this board' },
  { key: 'Backspace', code: 'Backspace', mod: true, action: 'reset canvas', feedback: 'resetting the canvas is not supported on this board' },
  { key: '0', code: 'Digit0', action: 'select eraser', feedback: 'use the canvas toolbar to select the eraser' },
  { key: 'e', code: 'KeyE', action: 'select eraser', feedback: 'use the canvas toolbar to select the eraser' },
  { key: 'o', code: 'KeyO', action: 'select ellipse', feedback: 'use the canvas toolbar to select the ellipse tool' },
  { key: 'q', code: 'KeyQ', action: 'toggle tool lock', feedback: 'use the canvas toolbar to lock the active tool' },
  // Bare slash is reserved for page search elsewhere, not an Excalidraw command on this canvas.
  { key: '/', code: 'Slash', action: 'suppress page search on canvas', feedback: 'use Find on canvas to search this board' },
]

export const mac = () => /Mac|iPhone|iPad/.test(globalThis.navigator?.platform ?? '')

const names: Record<string, string> = { ArrowDown: '↓', ArrowUp: '↑', ArrowLeft: '←', ArrowRight: '→', Enter: 'enter', Escape: 'esc', Backspace: 'backspace', ' ': 'space' }

// The key caps to show: the modifier first, then each key.
export const caps = ({ keys, mod }: Shortcut) => [...(mod ? [mac() ? '⌘' : mod === 'meta' ? 'meta' : 'ctrl'] : []), ...keys.map((key) => names[key] ?? key)]

// The aria-keyshortcuts value: each key a separate shortcut, the modifier joined to it.
export const ariaKeys = ({ keys, mod }: Shortcut) => keys.map((key) => {
  const name = key === ' ' ? 'Space' : key
  return mod ? `${mac() || mod === 'meta' ? 'Meta' : 'Control'}+${name.length === 1 ? name.toUpperCase() : name}` : name
}).join(' ')
