// A fake window and MutationObserver for src/onePress.ts, shared by its test files: onePress listens once, on the window
// it first sees. Import this before onePress. `dispatch` runs the window's capture listeners, as a browser does.
type Listener = (event: object) => void
const listeners = new Map<string, Set<Listener>>()
Object.defineProperty(globalThis, 'window', { configurable: true, writable: true, value: {
  addEventListener: (type: string, listener: Listener) => listeners.set(type, (listeners.get(type) ?? new Set()).add(listener)),
  removeEventListener: (type: string, listener: Listener) => listeners.get(type)?.delete(listener),
} })
export let busyEnds: (records: object[]) => void = () => {}
Object.defineProperty(globalThis, 'MutationObserver', { configurable: true, writable: true, value: class {
  constructor(callback: typeof busyEnds) { busyEnds = callback }
  observe() {}
} })

export const dispatch = (type: string, event: object) => { for (const listener of listeners.get(type) ?? []) listener(event) }
