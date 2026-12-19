import { useEffect, useRef, useState } from 'react'

export const copiedStatus = 'Copied'

// One copy action: writes `source` to the clipboard and holds the result (`Copied` or the failure text) for 2.5 s.
export function useCopy(source: string) {
  const [status, setStatus] = useState('')
  const timer = useRef<ReturnType<typeof setTimeout>>(undefined)
  useEffect(() => () => clearTimeout(timer.current), [])
  async function copy() {
    clearTimeout(timer.current)
    setStatus('')
    try {
      await navigator.clipboard.writeText(source)
      setStatus(copiedStatus)
    } catch {
      setStatus('Could not copy. Select the text and copy it.')
    }
    timer.current = setTimeout(() => setStatus(''), 2500)
  }
  return { status, copy }
}
