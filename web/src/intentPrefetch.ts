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

export function lazyRoute<T>(importModule: () => Promise<T>) {
  let module: Promise<T> | undefined
  const load = () => module ??= importModule().catch((error: unknown) => {
    module = undefined
    throw error
  })
  return { load, observe: intentPrefetch(load) }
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
