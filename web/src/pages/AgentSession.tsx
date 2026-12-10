import { createContext, type ReactNode, useContext, useEffect, useReducer, useRef, useState } from 'react'
import { useLocation } from 'react-router'
import { setUrlParams } from '../urlParams'
import { type Accounts, type ConversationRow, AgentRefusal, reportConnectionFailure, createConversation, type Engine, type EngineDetails, type EngineStatus, listConversations, readAccounts, readEngine } from './agentApi'
import { useAgentLogin } from './AgentLogin'
import { useAgentApprovals } from './useAgentApprovals'
import { useAgentDelivery, useAgentDrafts } from './useAgentDelivery'
import { useAgentThread } from './useAgentThread'

const Session = createContext<ReturnType<typeof useSession> | undefined>(undefined)

export const agentNavigationState = (path: string) => path === '/agent' ? { resumeAgent: true } : undefined

function useSession(dockOpen: boolean, onPage: boolean) {
  const { key, search, state } = useLocation()
  const params = new URLSearchParams(search)
  const selected = onPage ? params.get('id') || null : null
  // Undefined allows the first dock visit to resume recents. Null is an explicit unsent draft.
  const [retained, retain] = useState<string | null | undefined>(undefined)
  if (selected && selected !== retained) retain(selected)
  // Shell navigation resumes the thread; page controls that clear the id do not.
  const [entry, setEntry] = useState({ onPage, key, resume: false })
  const moved = onPage !== entry.onPage || key !== entry.key
  const resumes = moved ? onPage && (!entry.onPage || (!search && state?.resumeAgent === true)) : entry.resume
  if (moved) setEntry({ onPage, key, resume: resumes })
  const resume = onPage && !selected && resumes ? retained : null
  const id = (onPage ? selected ?? resume : retained) ?? null
  useEffect(() => {
    if (resume) void setUrlParams({ id: resume }, state?.resumeAgent ? { state: null } : undefined)
  }, [resume, key, state])
  const [activated, activate] = useState(false)
  if (!activated && (onPage || dockOpen)) activate(true)
  const [version, changed] = useReducer((n: number) => n + 1, 0)
  const [engine, setEngine] = useState<Engine>()
  const [hostContext, setHostContext] = useState(false)
  const [checking, setChecking] = useState(false)
  const statusRead = useRef<AbortController>(null)
  const [details, setDetails] = useState<Partial<EngineDetails>>()
  const [accounts, setAccounts] = useState<Accounts>()
  const [accountsError, setAccountsError] = useState(false)
  const accountRead = useRef<AbortController>(null)
  function checkAccounts() {
    accountRead.current?.abort()
    const ctrl = new AbortController()
    accountRead.current = ctrl
    void readAccounts(ctrl.signal).then((next) => {
      if (ctrl.signal.aborted) return
      setAccounts(next)
      setAccountsError(false)
    }, () => { if (!ctrl.signal.aborted) setAccountsError(true) })
  }
  function acceptAccounts(conversationId: string, rows: Accounts['accounts']) {
    accountRead.current?.abort()
    setAccounts((previous) => previous && { ...previous, resident_conversation_id: conversationId, accounts: rows })
  }
  const [loginVisible, setLoginVisible] = useState(false)
  const login = useAgentLogin(loginVisible, checkAccounts)
  const approvals = useAgentApprovals(changed, activated)
  const drafts = useAgentDrafts()

  function updateStatus({ engine, reason }: EngineStatus) {
    setEngine(engine)
    if (engine !== 'ready') reportConnectionFailure('status', new Error(reason || `engine ${engine}`))
  }

  function check() {
    statusRead.current?.abort()
    const ctrl = new AbortController()
    statusRead.current = ctrl
    setChecking(true)
    void readEngine(ctrl.signal).then((next) => {
      if (ctrl.signal.aborted) return
      setDetails(next.details)
      setHostContext(next.hostContext)
      updateStatus(next)
    }, (cause) => {
      if (ctrl.signal.aborted) return
      setDetails(undefined)
      setHostContext(false)
      setEngine('unavailable')
      reportConnectionFailure('status', cause)
    }).finally(() => { if (!ctrl.signal.aborted) setChecking(false) })
  }

  useEffect(() => {
    if (!activated) return
    check()
    checkAccounts()
    const resume = () => { if (!document.hidden) { check(); checkAccounts(); changed() } }
    window.addEventListener('focus', resume)
    document.addEventListener('visibilitychange', resume)
    return () => {
      statusRead.current?.abort()
      accountRead.current?.abort()
      window.removeEventListener('focus', resume)
      document.removeEventListener('visibilitychange', resume)
    }
  }, [activated])

  // The switcher and initial dock selection use the same recent conversation list.
  const [inbox, setInbox] = useState<{ rows?: ConversationRow[]; error?: string }>({})
  const [inboxRetry, retryInbox] = useReducer((n: number) => n + 1, 0)
  useEffect(() => {
    if (!dockOpen || onPage) return
    const ctrl = new AbortController()
    void listConversations(false, '', ctrl.signal).then((rows) => {
      if (ctrl.signal.aborted) return
      if (rows[0]) retain((current) => current === undefined ? rows[0].id : current)
      setInbox({ rows: rows.slice(0, 6) })
    }, (cause) => {
      if (ctrl.signal.aborted) return
      reportConnectionFailure('list', cause)
      setInbox(current => ({ ...current, error: 'Could not load conversations.' }))
    })
    return () => ctrl.abort()
  }, [dockOpen, onPage, version, inboxRetry])

  const thread = useAgentThread(id, { engine: (next) => { updateStatus(next); check(); checkAccounts() }, turn: () => { check(); checkAccounts() }, approval: approvals.receive, changed,
    reconnect: () => { check(); approvals.refresh(); changed() } })
  const ready = engine === 'ready' && (!id || thread.connected)
  const archived = !!thread.conversation?.archived_at
  const newConversation = useNewConversation(changed, drafts.pending.current)
  const canWrite = ready && !archived && !thread.running && (!!id || !newConversation.creating)
  const location = useRef({ onPage, id, browsingArchive: params.get('archived') === 'true' })
  location.current = { onPage, id, browsingArchive: params.get('archived') === 'true' }
  const draft = useAgentDelivery(id, drafts, thread.messages, canWrite, async (resolved, message) => {
    changed()
    check()
    checkAccounts()
    if (id === resolved) thread.dispatch({ delivery: message })
    if (id !== null || location.current.id !== null) return
    retain(resolved)
    if (location.current.onPage && !location.current.browsingArchive) await setUrlParams({ id: resolved, tab: null, q: null }, { push: true })
  }, () => updateStatus({ engine: 'unavailable' }), hostContext, check)

  return { id, retain, version, changed, engine, hostContext, checking, check, approvals, inbox, retryInbox,
    awaitingRecent: retained === undefined, thread, draft, newConversation, ready, archived, canWrite, details, accounts, accountsError, checkAccounts, acceptAccounts, login, setLoginVisible }
}

export function AgentSession({ children, dockOpen, onPage }: { children: ReactNode; dockOpen: boolean; onPage: boolean }) {
  const session = useSession(dockOpen, onPage)
  return <Session.Provider value={session}>{children}</Session.Provider>
}

export function useAgentSession() {
  const session = useContext(Session)
  if (!session) throw new Error('agent session owner missing')
  return session
}

function useNewConversation(changed: () => void, pending: Set<string | null>) {
  const [creating, setCreating] = useState(false)
  const [createError, setCreateError] = useState('')
  async function create(select: (id: string) => void | Promise<void>) {
    if (pending.has(null)) return
    pending.add(null)
    setCreating(true)
    setCreateError('')
    try {
      const row = await createConversation()
      changed()
      await select(row.id)
    } catch (cause) {
      setCreateError(cause instanceof AgentRefusal ? cause.message : 'creation not confirmed. check the list before retrying.')
      changed()
    } finally {
      pending.delete(null)
      setCreating(false)
    }
  }
  return { create, creating, createError }
}
