import { useCallback, useEffect, useRef, useState } from 'react'
import { AgentRefusal, type Approval, decideApproval, type Decision, pendingApprovals, readConversation } from './agentApi'

export function useAgentApprovals(changed: () => void, active: boolean) {
  const [pending, setPending] = useState<Approval[]>([])
  const [settled, setSettled] = useState<Map<string, Approval>>(new Map())
  const [busy, setBusy] = useState<Set<string>>(new Set())
  const [error, setError] = useState('')
  const [readError, setReadError] = useState('')
  const request = useRef<AbortController>(null)
  const deciding = useRef(new Set<string>())
  const terminal = useRef(new Set<string>())

  const refresh = useCallback(() => {
    request.current?.abort()
    const ctrl = new AbortController()
    request.current = ctrl
    void pendingApprovals(ctrl.signal).then((rows) => {
      if (ctrl.signal.aborted) return
      setPending(rows.filter((row) => !terminal.current.has(row.id)))
      setReadError('')
    }, () => {
      if (!ctrl.signal.aborted) setReadError('cannot refresh pending approvals.')
    })
  }, [])

  useEffect(() => {
    if (!active) return
    const resume = () => { if (!document.hidden) refresh() }
    refresh()
    const timer = setInterval(resume, 30_000)
    window.addEventListener('focus', resume)
    document.addEventListener('visibilitychange', resume)
    return () => {
      request.current?.abort()
      clearInterval(timer)
      window.removeEventListener('focus', resume)
      document.removeEventListener('visibilitychange', resume)
    }
  }, [active, refresh])

  function receive(approval: Approval) {
    if (terminal.current.has(approval.id)) return
    // An in-flight list read must not replace a newer event with an older pending list.
    request.current?.abort()
    if (approval.state !== 'pending') {
      terminal.current.add(approval.id)
      setSettled((rows) => new Map(rows).set(approval.id, approval))
    }
    setPending((rows) => {
      const rest = rows.filter((row) => row.id !== approval.id)
      return approval.state === 'pending' ? [...rest, approval] : rest
    })
    refresh()
  }

  async function decide(approval: Approval, decision: Decision) {
    const { id, conversation_id } = approval
    if (approval.state !== 'pending' || deciding.current.has(id) || terminal.current.has(id)) return
    deciding.current.add(id)
    setBusy(new Set(deciding.current))
    setError('')
    try {
      receive(await decideApproval(id, decision))
    } catch (cause) {
      // A lost response may be a completed decision. Read state before making the buttons actionable again.
      try {
        const snapshot = await readConversation(conversation_id, new AbortController().signal)
        const current = snapshot.approvals.find((row) => row.id === id)
        if (current) receive(current)
        if (current?.state === 'pending' || !current) setError(cause instanceof AgentRefusal ? cause.message : 'decision not confirmed. check the approval before retrying.')
      } catch {
        setError('decision not confirmed. refresh before retrying.')
      }
      refresh()
    } finally {
      deciding.current.delete(id)
      setBusy(new Set(deciding.current))
      changed()
    }
  }

  return { pending, settled, receive, refresh, busy, decide, error, readError }
}
