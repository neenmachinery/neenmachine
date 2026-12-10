import { type ReactNode, useId, useLayoutEffect, useRef } from 'react'
import { Button, composing, Glyph, Icon, IconButton } from '../ui'
import { accountExhausted, type ContextLabel } from './agentApi'
import { useAgentSession } from './AgentSession'
import { type useAgentDelivery } from './useAgentDelivery'
import { type useAgentThread } from './useAgentThread'

function fitDraft(field: HTMLTextAreaElement) {
  const scrollTop = field.scrollTop
  field.style.height = 'auto'
  field.style.height = `${field.scrollHeight}px`
  field.scrollTop = scrollTop
}

// One recovery surface. Restore the connection before offering a delivery retry.
export function AgentFeedback({ edit }: { edit?: () => void }) {
  const { engine, checking, check, thread, draft, canWrite, ready } = useAgentSession()
  const { failure } = draft
  let banner: { title: string; detail: string; tone: 'warn' | 'danger'; actions?: ReactNode }
  if (engine === 'unavailable' || engine === 'connecting') {
    banner = { title: engine === 'connecting' ? 'Connecting to the agent' : 'Agent offline', tone: 'warn',
      detail: 'Try the connection again before sending.',
      actions: <Button busy={checking} onClick={thread.connectionIssue ? thread.reconnect : check}>Retry</Button> }
  } else if (thread.connectionIssue) {
    const issue = thread.connectionIssue
    banner = { title: issue === 'stream' ? 'Live updates paused' : issue === 'missing' ? 'Conversation not found' : 'Could not load the conversation',
      tone: 'warn', detail: issue === 'missing' ? 'Try again or select another conversation.' : 'Reconnect to catch up and send messages.',
      actions: <Button busy={checking} onClick={thread.reconnect}>Reconnect now</Button> }
  } else if (!edit) return null
  else if (failure) {
    banner = { title: failure.unknown ? 'Delivery not confirmed' : 'Message not sent', tone: 'danger',
      detail: draft.error || (failure.unknown ? 'Retry the original message without sending it twice. You can edit your draft, but resolve this send first.'
        : 'Retry the original message or keep editing your draft.'),
      actions: <><Button disabled={!canWrite} busy={draft.sending} onClick={() => void draft.deliver(failure.body)}>Retry safely</Button>
        <Button disabled={!ready} busy={draft.sending} onClick={() => { draft.keepEditing(); edit() }}>Keep editing</Button></> }
  } else if (draft.error || thread.error === accountExhausted) {
    banner = { title: draft.error || accountExhausted, detail: draft.error && thread.error === accountExhausted ? accountExhausted : '', tone: 'warn' }
  } else if (thread.error && !thread.messages.some(message => message.role === 'notice' && message.text === thread.error)) {
    banner = { title: 'The last action could not be completed', detail: 'Check the conversation before trying again.', tone: 'danger' }
  } else return null
  return <div className={`agent-banner ${banner.tone}`}>
    <div role="status"><strong>{banner.title}</strong>{banner.detail && <p>{banner.detail}</p>}</div>
    {banner.actions && <div className="agent-actions">{banner.actions}</div>}
  </div>
}

export function AgentComposer({ id, draft, ready, canWrite, thread, context, removeContext, focusOnReady, stage, newConversation, prompts }: {
  id: string | null; draft: ReturnType<typeof useAgentDelivery>; ready: boolean; canWrite: boolean
  stage: boolean; newConversation: boolean; prompts?: string[]
  thread: ReturnType<typeof useAgentThread>; context?: ContextLabel; removeContext: () => void; focusOnReady: boolean
}) {
  const { running } = thread
  const composer = useRef<HTMLTextAreaElement>(null)
  const focused = useRef(false)
  useLayoutEffect(() => {
    if (!focusOnReady || !ready || focused.current) return
    focused.current = true
    composer.current?.focus()
  }, [focusOnReady, ready])
  useLayoutEffect(() => {
    const field = composer.current
    if (field && !CSS.supports('field-sizing: content')) fitDraft(field)
  }, [draft.text])
  useLayoutEffect(() => {
    const field = composer.current
    if (!field || CSS.supports('field-sizing: content')) return
    let width = field.clientWidth
    const observer = new ResizeObserver(() => {
      if (width === field.clientWidth) return
      width = field.clientWidth
      fitDraft(field)
    })
    observer.observe(field)
    return () => observer.disconnect()
  }, [])
  const field = useId()
  const blocked = !canWrite || !!draft.failure
  function send(text: string) {
    if (blocked || draft.sending || !text) return
    void draft.deliver({ conversation_id: id, text, delivery_id: crypto.randomUUID(),
      ...(newConversation && { new_conversation: true }), ...(context && { context: { kind: context.kind, id: context.id } }) })
  }
  return <form className="agent-form" onSubmit={(event) => {
      event.preventDefault()
      send(draft.text.trim())
    }}>
      {stage && <div className="agent-start-intro">
        <h2>What can I help with?</h2>
        <p>Search your workspace, make sense of updates, or plan what to do next.</p>
      </div>}
      <AgentFeedback edit={() => composer.current?.focus()} />
      <div className="agent-compose-card">
        {context && <div className="agent-context-chip"><span title={context.label}>{context.label}</span>
          <IconButton aria-label="remove page context" disabled={draft.sending} onClick={removeContext}><Icon name="close" /></IconButton>
        </div>}
        <label className="sr-only" htmlFor={field}>message</label>
        <div className="agent-compose">
          <textarea id={field} className="input" ref={composer} rows={1} maxLength={8000}
            placeholder="write a message" disabled={!ready} readOnly={draft.sending} value={draft.text} onChange={(event) => draft.edit(event.target.value)}
            onKeyDown={(event) => {
              if (event.key !== 'Enter' || event.shiftKey || event.altKey || event.ctrlKey || event.metaKey || composing(event)
                || !window.matchMedia('(pointer: fine)').matches) return
              event.preventDefault()
              if (!blocked && !draft.sending) event.currentTarget.form?.requestSubmit()
            }} />
          {running ? <Button className="agent-stop" aria-label="stop generating" title="stop generating" busy={thread.aborting}
            onClick={() => void thread.abort()}><Glyph name="stop" /></Button> :
            <Button type="submit" className="primary" aria-label="send message" title="send message" disabled={blocked || !draft.text.trim()} busy={draft.sending}>
              <Glyph name="up" />
            </Button>}
        </div>
        <p className="agent-status agent-compose-hint">enter to send, shift+enter for a new line</p>
      </div>
      {prompts && (stage || (!draft.text.trim() && !running && !draft.sending && !draft.failure)) &&
        <div className="agent-prompts" role="group" aria-label="suggested prompts">
          {prompts.map((prompt) => <Button key={prompt} className="ghost" disabled={blocked || draft.sending || !!draft.text.trim()}
            onClick={() => send(prompt)}>{prompt}</Button>)}
        </div>}
    </form>
}
