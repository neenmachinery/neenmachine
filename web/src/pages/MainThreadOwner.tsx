import { createContext, type ReactNode, useContext } from 'react'
import { type MainThread, useMainThread } from './useMainThread'

const Thread = createContext<MainThread | null>(null)

export function MainThreadOwner({ enabled, children }: { enabled: boolean; children: ReactNode }) {
  return <Thread.Provider value={useMainThread(enabled)}>{children}</Thread.Provider>
}

export function useResidentThread() {
  const thread = useContext(Thread)
  if (!thread) throw new Error('main thread owner is missing')
  return thread
}
