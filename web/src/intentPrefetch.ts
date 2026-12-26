import { useLayoutEffect, useRef } from 'react'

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

function once<T>(importModule: () => Promise<T>) {
  let module: Promise<T> | undefined
  return () => module ??= importModule().catch((error: unknown) => {
    module = undefined
    throw error
  })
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
