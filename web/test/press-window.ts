// A fake window and MutationObserver for src/onePress.ts, shared by its test files. Each file installs them with
// `useGlobals(pressGlobals)` before it imports onePress, and guards no element before its first test: onePress listens
// once, on the window it first sees. `dispatch` runs the window's capture listeners, as a browser does.
type Listener = (event: object) => void
const listeners = new Map<string, Set<Listener>>()
export let busyEnds: (records: object[]) => void = () => {}
export const pressGlobals = {
  window: {
    addEventListener: (type: string, listener: Listener) => listeners.set(type, (listeners.get(type) ?? new Set()).add(listener)),
    removeEventListener: (type: string, listener: Listener) => listeners.get(type)?.delete(listener),
  },
  MutationObserver: class {
    constructor(callback: typeof busyEnds) { busyEnds = callback }
    observe() {}
  },
}

export const dispatch = (type: string, event: object) => { for (const listener of listeners.get(type) ?? []) listener(event) }
