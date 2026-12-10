import { createContext, type ReactNode, useContext, useLayoutEffect, useState } from 'react'
import { useLocation } from 'react-router'
import { type ContextLabel, type ContextRef } from './pages/agentApi'

type Selection = { path: string; ref: ContextLabel }
const Register = createContext<(selection: Selection | undefined) => void>(() => {})
const PageContext = createContext<{ context?: ContextLabel; removeContext: () => void }>({ removeContext: () => {} })

export function AgentContextOwner({ children }: { children: ReactNode }) {
  const { pathname } = useLocation()
  const [selection, setSelection] = useState<Selection>()
  const ref = selection?.path === pathname ? selection.ref : undefined
  const key = ref ? `${pathname}:${ref.kind}:${ref.id}` : undefined
  const [removed, remove] = useState<string>()
  if (removed !== undefined && removed !== key) remove(undefined)
  return <Register.Provider value={setSelection}>
    <PageContext.Provider value={{ context: key === removed ? undefined : ref, removeContext: () => remove(key) }}>{children}</PageContext.Provider>
  </Register.Provider>
}

export function useAgentContextRef(kind: ContextRef['kind'], id: string | number | undefined | null, label: string | undefined) {
  const register = useContext(Register)
  const { pathname } = useLocation()
  useLayoutEffect(() => {
    if (id == null || !label) return
    register({ path: pathname, ref: { kind, id: String(id), label } })
    return () => register(undefined)
  }, [kind, id, label, pathname, register])
}

export const useAgentPageContext = () => useContext(PageContext)
