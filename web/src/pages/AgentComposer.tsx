import { useId, useLayoutEffect, useRef } from 'react'
import { Button, composing, Glyph, Icon, IconButton } from '../ui'
import { accountExhausted, type ContextLabel } from './agentApi'
import { type useAgentDelivery } from './useAgentDelivery'
import { type useAgentThread } from './useAgentThread'

function fitDraft(field: HTMLTextAreaElement) {
  const scrollTop = field.scrollTop
  field.style.height = 'auto'
  field.style.height = `${field.scrollHeight}px`
  field.scrollTop = scrollTop
}

export function AgentComposer({ id, draft, ready, canWrite, unavailable, checking, check, thread, context, removeContext, focusOnReady, stage, newConversation, prompts }: {
  id: string | null; draft: ReturnType<typeof useAgentDelivery>; ready: boolean; canWrite: boolean; unavailable: boolean
  stage: boolean; newConversation: boolean; prompts?: string[]
  checking: boolean; check: () => void; thread: ReturnType<typeof useAgentThread>; context?: ContextLabel; removeContext: () => void; focusOnReady: boolean
}) {
  const { messages, running } = thread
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
  const error = draft.error || thread.error
  const blocked = !canWrite || !!draft.failed || draft.unresolved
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
      {unavailable && <div className="agent-actions"><span role="status">agent unavailable</span><Button busy={checking} onClick={check}>retry connection</Button></div>}
      {error && <p className={error !== accountExhausted && messages.at(-1)?.role === 'notice' && messages.at(-1)?.text === error ? 'sr-only' : 'agent-error'} role="alert">{error}</p>}
      {thread.error === accountExhausted && error !== accountExhausted && <p className="agent-error" role="alert">{accountExhausted}</p>}
      {draft.failed && !draft.failedOnServer && <div className="agent-actions agent-delivery">
        <span role="status">{draft.failed.unknown ? 'delivery unknown' : 'message not sent'}</span>
        <Button disabled={!canWrite} busy={draft.sending} onClick={() => draft.failed && void draft.deliver(draft.failed.body)}>retry delivery</Button>
        {!draft.failed.unknown && <Button busy={draft.sending} onClick={() => { draft.clearFailure(); composer.current?.focus() }}>edit message</Button>}
      </div>}
      <div className="agent-compose-card">
        {context && <div className="agent-context-chip"><span title={context.label}>{context.label}</span>
          <IconButton aria-label="remove page context" disabled={draft.sending} onClick={removeContext}><Icon name="close" /></IconButton>
        </div>}
        <label className="sr-only" htmlFor={field}>message</label>
        <div className="agent-compose">
          <textarea id={field} className="input" ref={composer} rows={1} maxLength={8000}
            placeholder="write a message" disabled={!ready} readOnly={!!draft.failed || draft.sending} value={draft.text} onChange={(event) => draft.edit(event.target.value)}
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
      {prompts && (stage || (!draft.text.trim() && !running && !draft.sending && !draft.failed)) &&
        <div className="agent-prompts" role="group" aria-label="suggested prompts">
          {prompts.map((prompt) => <Button key={prompt} className="ghost" disabled={blocked || draft.sending || !!draft.text.trim()}
            onClick={() => send(prompt)}>{prompt}</Button>)}
        </div>}
    </form>
}
