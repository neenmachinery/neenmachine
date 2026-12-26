import { useEffect, useLayoutEffect, useRef, useState } from 'react'

// One clock per target. A release only withdraws interest; it never aborts work.
export function intentPrefetch(start: () => unknown) {
  let observers = 0
  let timer: ReturnType<typeof setTimeout> | undefined
  return () => {
    if (++observers === 1) timer = setTimeout(async () => {
      timer = undefined
      try { await start() } catch { /* speculative; the actual navigation can retry */ }
    }, 80)
    return () => {
      if (--observers === 0 && timer !== undefined) {
        clearTimeout(timer)
        timer = undefined
      }
    }
  }
}

// One import, tried again after a failure. `loaded()` is the module once it has arrived, so a component renders it at once.
export function once<T>(importModule: () => Promise<T>) {
  let module: Promise<T> | undefined
  let value: T | undefined
  const load = () => module ??= importModule().then((arrived) => value = arrived, (error: unknown) => {
    module = undefined
    throw error
  })
  return Object.assign(load, { loaded: () => value })
}

// A module a component imports lazily: rendered at once when it has arrived, else imported on mount; `retry` after a failure.
export function useLazyModule<T>(load: ReturnType<typeof once<T>>) {
  const [module, setModule] = useState(load.loaded)
  const [failed, setFailed] = useState(false)
  useEffect(() => {
    if (module || failed) return
    let live = true
    load().then((arrived) => { if (live) setModule(() => arrived) }, () => { if (live) setFailed(true) })
    return () => { live = false }
  }, [load, module, failed])
  return { module, failed, retry: () => setFailed(false) }
}

// A route's page module, and its optional data module: the route's loader, without the page, so the router starts
// the route's first read beside the page chunk instead of after it. Intent loads both, and never runs the loader.
export function lazyRoute<T, D = never>(importModule: () => Promise<T>, importData?: () => Promise<D>) {
  const load = once(importModule)
  const data = importData && once(importData)
  return { load, data, observe: intentPrefetch(() => Promise.all([load(), data?.()])) }
}

export function useIntent(observe?: ReturnType<typeof intentPrefetch>) {
  const pointer = useRef<(() => void) | undefined>(undefined)
  const focus = useRef<(() => void) | undefined>(undefined)
  const leave = () => { pointer.current?.(); pointer.current = undefined }
  const blur = () => { focus.current?.(); focus.current = undefined }
  useLayoutEffect(() => () => { leave(); blur() }, [observe])
  if (!observe) return
  return {
    onPointerEnter: (event: { pointerType: string }) => {
      if (event.pointerType !== 'touch') pointer.current ??= observe()
    },
    onPointerLeave: leave,
    onFocus: () => { focus.current ??= observe() },
    onBlur: blur,
  }
}
