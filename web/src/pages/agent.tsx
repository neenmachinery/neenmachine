import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Button, composing, PageHeader, StateMessage } from '../ui'
import { abortTurn, AgentRefusal, type Delivery, type Engine, latestConversation, type Message, readConversation, readEngine, sendDelivery, type Tool, watchEvents } from './agentApi'

function upsert(messages: Message[], message: Message) {
  return messages.some(({ id }) => id === message.id)
    ? messages.map((row) => row.id === message.id ? message : row)
    : [...messages, message]
}

function ToolText({ tool }: { tool: Tool }) {
  return <><div className="chat-byline"><strong>{tool.name}</strong><span>{tool.status}</span></div>
    {tool.summary && <p className="chat-text">{tool.summary}</p>}</>
}

export function Component() {
  const [id, setId] = useState<string | null>()
  const [title, setTitle] = useState('conversation')
  const [engine, setEngine] = useState<Engine>()
  const [connected, setConnected] = useState(false)
  const [checking, setChecking] = useState(false)
  const [messages, setMessages] = useState<Message[]>([])
  const [partial, setPartial] = useState<{ id: string; text: string }>()
  const [tools, setTools] = useState<Tool[]>([])
  const [running, setRunning] = useState(false)
  const [error, setError] = useState('')
  const [draft, setDraft] = useState('')
  const [failed, setFailed] = useState<{ body: Delivery; unknown: boolean }>()
  const [sending, setSending] = useState(false)
  const [aborting, setAborting] = useState(false)
  const busy = useRef(false)
  const scroll = useRef<HTMLDivElement>(null)
  const follow = useRef(true)
  const composer = useRef<HTMLTextAreaElement>(null)
  const statusRead = useRef<AbortController | null>(null)

  async function checkStatus(loadLatest: boolean) {
    statusRead.current?.abort()
    const ctrl = new AbortController()
    statusRead.current = ctrl
    setChecking(true)
    if (loadLatest) void latestConversation(ctrl.signal).then((latest) => {
      if (!ctrl.signal.aborted) setId(latest)
    }, () => {
      if (!ctrl.signal.aborted) setError('cannot load conversations. retry to check again.')
    })
    try {
      const state = await readEngine(ctrl.signal)
      if (!ctrl.signal.aborted) setEngine(state)
    } catch {
      if (!ctrl.signal.aborted) setEngine('unavailable')
    } finally {
      if (!ctrl.signal.aborted) setChecking(false)
    }
  }

  useEffect(() => {
    void checkStatus(true)
    return () => statusRead.current?.abort()
  }, [])

  useEffect(() => {
    if (!id) return
    const ctrl = new AbortController()
    let cursor: number | undefined
    let retry: ReturnType<typeof setTimeout>
    async function connect(conversationId: string) {
      try {
        const snapshot = await readConversation(conversationId, ctrl.signal)
        if (ctrl.signal.aborted) return
        const watermark = snapshot.last_event_id
        const committed = new Set(snapshot.messages.map((message) => message.id))
        const committedTools = new Set(snapshot.messages.map((message) => message.tool?.call_id))
        setTitle(snapshot.title)
        setMessages(snapshot.messages)
        setRunning(snapshot.running)
        setPartial((row) => row && snapshot.running && !committed.has(row.id) ? row : undefined)
        setTools((rows) => snapshot.running ? rows.filter((row) => !committedTools.has(row.call_id)) : [])
        await watchEvents(conversationId, cursor ?? watermark, ctrl.signal, () => setConnected(true), (eventId, event) => {
          cursor = eventId
          // The snapshot already includes committed events through its watermark. Replay only missing transient text/tools.
          if (event.type === 'delta' && !committed.has(event.key) && (eventId > watermark || snapshot.running)) {
            setPartial((row) => ({ id: event.key, text: (row?.id === event.key ? row.text : '') + event.text }))
          } else if (event.type === 'tool' && !committedTools.has(event.tool.call_id) && (eventId > watermark || snapshot.running)) {
            const { tool } = event
            setTools((rows) => [...rows.filter((row) => row.call_id !== tool.call_id), tool])
          } else if (event.type === 'message' && eventId > watermark) {
            const { message } = event
            committed.add(message.id)
            if (message.tool) committedTools.add(message.tool.call_id)
            setMessages((rows) => upsert(rows, message))
            setPartial((row) => row?.id === message.id ? undefined : row)
            setTools((rows) => rows.filter((row) => row.call_id !== message.tool?.call_id))
          } else if (event.type === 'turn') {
            if (!event.running) {
              setPartial(undefined)
              setTools((rows) => rows.filter((row) => row.status !== 'running'))
            }
            if (eventId > watermark) {
              setRunning(event.running)
              if (event.error) setError(event.error)
            }
          } else if (event.type === 'status' && eventId > watermark) {
            setEngine(event.engine)
          }
        })
      } catch {
        // History remains on screen on either a failed snapshot or a dropped stream.
      }
      if (ctrl.signal.aborted) return
      setConnected(false)
      retry = setTimeout(() => {
        void checkStatus(false)
        void connect(conversationId)
      }, 2_000)
    }
    void connect(id)
    return () => { ctrl.abort(); clearTimeout(retry) }
  }, [id])

  useLayoutEffect(() => {
    if (follow.current && scroll.current) scroll.current.scrollTop = scroll.current.scrollHeight
  }, [messages, partial, tools])

  const unavailable = engine === 'unavailable' || engine === 'connecting'
  const ready = engine === 'ready' && id !== undefined && (id === null || connected)
  const canWrite = ready && !running && !sending
  const unresolved = messages.some((message) => message.state === 'delivery_unknown')
  const blocked = !ready || running || !!failed || unresolved || !draft.trim()
  const failedOnServer = messages.find((message) => failed && message.delivery_id === failed.body.delivery_id)
  const usingTool = tools.some((tool) => tool.status === 'running') || messages.some((message) => message.tool?.status === 'running')
  const status = unavailable ? '' : !ready ? 'reconnecting' : running && usingTool ? 'using tool' : running || sending ? 'thinking' : ''

  useEffect(() => {
    if (failedOnServer?.state === 'sent') {
      setFailed(undefined)
      setDraft((text) => text.trim() === failedOnServer.text ? '' : text)
      setError('')
    }
  }, [failedOnServer])

  async function deliver(body: Delivery) {
    if (!canWrite || busy.current) return
    busy.current = true
    setSending(true)
    setError('')
    try {
      const result = await sendDelivery(body)
      follow.current = true
      // An SSE confirmation can beat an older POST response. Never downgrade a confirmed delivery.
      setMessages((rows) => rows.some((row) => row.id === result.message.id && row.state === 'sent')
        ? rows : upsert(rows, result.message))
      setId(result.conversation_id)
      setFailed(result.message.state === 'delivery_unknown' ? { body, unknown: true } : undefined)
      if (!unresolved) setDraft('')
    } catch (cause) {
      if (cause instanceof AgentRefusal) {
        if (cause.code === 'engine_unavailable') setEngine('unavailable')
        setError(cause.message)
      }
      setFailed((previous) => ({ body, unknown: previous?.unknown === true || !(cause instanceof AgentRefusal) }))
    } finally {
      busy.current = false
      setSending(false)
    }
  }

  async function abort() {
    if (!id || aborting) return
    setAborting(true)
    setError('')
    try { await abortTurn(id) } catch (cause) {
      setError(cause instanceof AgentRefusal ? cause.message : 'abort not confirmed. try again if the turn is still running.')
    } finally { setAborting(false) }
  }

  return <main className="agent">
    <PageHeader title="agent"><span className="agent-status" role="status">{status}</span></PageHeader>
    <section className="agent-thread" aria-label={title}>
      {id && <h2 className="agent-title">{title}</h2>}
      <div className="chat-scroll" ref={scroll} role="region" aria-label="message history" tabIndex={0}
        onScroll={(event) => {
          const box = event.currentTarget
          follow.current = box.scrollHeight - box.clientHeight - box.scrollTop < 32
        }}>
        {messages.length || partial || tools.length ? <ol className="chat-bubbles">
          {messages.map((message) => <li className={`chat-bubble${message.role === 'user' ? ' right' : ''}`} key={message.id}>
            {message.tool ? <ToolText tool={message.tool} /> : <>
              <div className="chat-byline"><strong>{message.role === 'user' ? 'you' : message.role === 'assistant' ? 'agent' : message.role}</strong></div>
              {message.text && <p className="chat-text">{message.text}</p>}
            </>}
            {message.state === 'delivery_unknown' && message.delivery_id && <div className="agent-delivery">
              <span>delivery unknown</span><Button disabled={!ready || running} busy={sending} onClick={() => void deliver(
                failed?.body.delivery_id === message.delivery_id ? failed.body :
                  { conversation_id: id ?? null, delivery_id: message.delivery_id!, text: message.text })}>retry delivery</Button>
            </div>}
          </li>)}
          {tools.map((tool) => <li className="chat-bubble" key={`tool:${tool.call_id}`}><ToolText tool={tool} /></li>)}
          {partial && <li className="chat-bubble" key={partial.id}>
            <div className="chat-byline"><strong>agent</strong></div><p className="chat-text">{partial.text}</p>
          </li>}
        </ol> : id === null && <div className="agent-empty"><StateMessage message="send a message to start a conversation." /></div>}
      </div>
      <form className="agent-form" onSubmit={(event) => {
        event.preventDefault()
        if (blocked || sending) return
        void deliver({ conversation_id: id ?? null, text: draft.trim(), delivery_id: crypto.randomUUID() })
      }}>
        {unavailable && <div className="agent-delivery"><span role="status">agent unavailable</span>
          <Button busy={checking} onClick={() => { setError(''); void checkStatus(id === undefined) }}>retry</Button></div>}
        {/* a committed notice already shows this text in the history: announce it, do not show it twice */}
        {error && <p className={messages.at(-1)?.role === 'notice' && messages.at(-1)?.text === error ? 'sr-only' : 'agent-error'}
          role="alert">{error}</p>}
        {!unavailable && id === undefined && error && <Button busy={checking} onClick={() => { setError(''); void checkStatus(true) }}>retry</Button>}
        {failed && !failedOnServer && <div className="agent-delivery">
          <span role="status">{failed.unknown ? 'delivery unknown' : 'message not sent'}</span>
          <Button disabled={!ready || running} busy={sending} onClick={() => void deliver(failed.body)}>retry delivery</Button>
          {!failed.unknown && <Button busy={sending} onClick={() => { setFailed(undefined); setError(''); composer.current?.focus() }}>edit message</Button>}
        </div>}
        <label className="sr-only" htmlFor="agent-message">message</label>
        <div className="agent-compose"><textarea id="agent-message" className="input" ref={composer} rows={2} maxLength={8000}
          placeholder="write a message" disabled={!ready} readOnly={!!failed || sending} value={draft} onChange={(event) => setDraft(event.target.value)}
          onKeyDown={(event) => {
            if (event.key !== 'Enter' || event.shiftKey || event.altKey || event.ctrlKey || event.metaKey || composing(event)
              || window.matchMedia('(pointer: coarse)').matches) return
            event.preventDefault()
            if (!blocked && !sending) event.currentTarget.form?.requestSubmit()
          }} />
          {running ? <Button busy={aborting} onClick={() => void abort()}>abort</Button> :
            <Button type="submit" className="primary" disabled={blocked} busy={sending}>send</Button>}
        </div>
        <p className="agent-status agent-compose-hint">enter to send, shift+enter for a new line</p>
      </form>
    </section>
  </main>
}
