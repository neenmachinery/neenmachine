// Every keyboard shortcut the app binds, in one table: the `?` help, the key hints (sidebar tips, palette foot,
// search box) and aria-keyshortcuts all read it, and the single-key hotkeys match against it. `keys` are
// `KeyboardEvent.key` values, each one alone a way to do `what`; `mod` adds ⌘ on a Mac, ctrl elsewhere; `meta` always uses the Meta key.
// web/test/shell.test.ts checks that every key a keydown handler compares is in this table.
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
    image: { keys: ['9'], what: 'show why canvas images are unavailable' },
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

export const mac = () => /Mac|iPhone|iPad/.test(globalThis.navigator?.platform ?? '')

const names: Record<string, string> = { ArrowDown: '↓', ArrowUp: '↑', ArrowLeft: '←', ArrowRight: '→', Enter: 'enter', Escape: 'esc', Backspace: 'backspace', ' ': 'space' }

// The key caps to show: the modifier first, then each key.
export const caps = ({ keys, mod }: Shortcut) => [...(mod ? [mac() ? '⌘' : mod === 'meta' ? 'meta' : 'ctrl'] : []), ...keys.map((key) => names[key] ?? key)]

// The aria-keyshortcuts value: each key a separate shortcut, the modifier joined to it.
export const ariaKeys = ({ keys, mod }: Shortcut) => keys.map((key) => {
  const name = key === ' ' ? 'Space' : key
  return mod ? `${mac() || mod === 'meta' ? 'Meta' : 'Control'}+${name.length === 1 ? name.toUpperCase() : name}` : name
}).join(' ')
