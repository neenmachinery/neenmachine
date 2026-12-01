import { type FormEvent, type KeyboardEvent, useEffect, useRef, useState } from 'react'
import { type LoaderFunctionArgs, useLoaderData } from 'react-router'
import { readJson } from '../api'
import { PageHeader } from '../AppShell'

type Voices = { voices: { id: string; label: string }[]; default_voice: string; max_text: number }
type Status = { message: string; kind: 'info' | 'busy' | 'error' }

export async function loader({ request }: LoaderFunctionArgs): Promise<Voices> {
  const response = await fetch('/tts/api/voices', { signal: request.signal, cache: 'no-store' })
  return readJson(response, (body) => Array.isArray(body?.voices))
}

async function modelLoaded(): Promise<boolean | null> {
  try {
    const response = await fetch('/tts/healthz', { cache: 'no-store' })
    return (await response.json()).model === 'loaded'
  } catch {
    return null
  }
}

async function errorText(response: Response): Promise<string> {
  let detail: unknown = null
  try {
    detail = (await response.json()).detail
  } catch {}
  if (Array.isArray(detail)) {
    detail = detail.map((e: { loc: string[]; msg: string }) => `${e.loc.at(-1)}: ${e.msg.replace(/^Value error, /, '')}`).join('; ')
  }
  const message = typeof detail === 'string' && detail ? detail : `request failed (${response.status})`
  return response.status === 503 ? `model unavailable: ${message}` : message
}

const modifier = /Mac|iPhone|iPad/.test(navigator.platform) ? 'cmd' : 'ctrl'

export function Component() {
  const { voices, default_voice, max_text } = useLoaderData<typeof loader>()
  const [text, setText] = useState('')
  const [voice, setVoice] = useState(default_voice)
  const [speed, setSpeed] = useState(1)
  const [format, setFormat] = useState<'wav' | 'mp3'>('wav')
  const [loaded, setLoaded] = useState<boolean | null>(null)
  const [busy, setBusy] = useState(false)
  const [status, setStatus] = useState<Status>({ message: '', kind: 'info' })
  const [elapsed, setElapsed] = useState('')
  const [audio, setAudio] = useState<{ url: string; format: string } | null>(null)
  const player = useRef<HTMLAudioElement>(null)

  // The API counts characters as code points, as the spread operator does.
  const length = [...text].length
  const over = length - max_text
  const canSpeak = !busy && over <= 0 && text.trim() !== ''

  useEffect(() => void modelLoaded().then(setLoaded), [])
  useEffect(() => {
    if (!audio) return
    player.current?.play().catch(() => setStatus({ message: 'ready. press play to listen.', kind: 'info' }))
    return () => URL.revokeObjectURL(audio.url)
  }, [audio])

  async function speak(event: FormEvent) {
    event.preventDefault()
    if (!canSpeak) return
    setBusy(true)
    const started = performance.now()
    // While the model is cold, poll health so the status changes once weights are in memory.
    let cold = (await modelLoaded()) === false
    let done = false
    const tick = async () => {
      if (cold && (await modelLoaded())) {
        cold = false
        setLoaded(true)
      }
      if (done) return
      const seconds = Math.round((performance.now() - started) / 1000)
      setStatus(cold
        ? { message: 'loading the model. the first request can take a while, longer if it downloads weights.', kind: 'busy' }
        : { message: 'synthesizing…', kind: 'busy' })
      setElapsed(seconds >= 1 ? ` ${seconds} s` : '')
    }
    void tick()
    const timer = window.setInterval(() => void tick(), 1000)
    try {
      const response = await fetch('/tts/api/synthesize', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text, voice, speed, format }),
      })
      if (!response.ok) throw new Error(await errorText(response))
      setAudio({ url: URL.createObjectURL(await response.blob()), format })
      setStatus({ message: `ready in ${((performance.now() - started) / 1000).toFixed(1)} s.`, kind: 'info' })
    } catch (error) {
      const message = error instanceof TypeError ? 'cannot reach the tts service. check the connection and try again.' : String((error as Error).message)
      setStatus({ message, kind: 'error' })
    } finally {
      done = true
      window.clearInterval(timer)
      setElapsed('')
      setBusy(false)
      void modelLoaded().then(setLoaded)
    }
  }

  function submitShortcut(event: KeyboardEvent<HTMLFormElement>) {
    if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) {
      event.preventDefault()
      event.currentTarget.requestSubmit()
    }
  }

  return (
    <main className="page tts">
      <title>text to speech · neenmachine</title>
      <PageHeader title="text to speech">
        <span className="header-note">kokoro, english{loaded === null ? '' : loaded ? ' · model loaded' : ' · model loads on first use'}</span>
      </PageHeader>

      <div className="page-body">
        <form className="form" onSubmit={(event) => void speak(event)} onKeyDown={submitShortcut}>
          <div className="field">
            <div className="field-label">
              <label htmlFor="tts-text">text</label>
              <span id="tts-count" className={over > 0 ? 'count over' : 'count'}>{length} / {max_text}</span>
            </div>
            <textarea
              id="tts-text" className="input" rows={8} required spellCheck value={text} onChange={(event) => setText(event.target.value)}
              aria-describedby="tts-count tts-limit" placeholder="type or paste english text"
            />
            <p id="tts-limit" className="field-error" aria-live="polite">
              {over > 0 ? `remove ${over} character${over === 1 ? '' : 's'} to speak.` : ''}
            </p>
          </div>

          <div className="field-row">
            <div className="field">
              <label className="field-label" htmlFor="tts-voice">voice</label>
              <select id="tts-voice" className="select" value={voice} onChange={(event) => setVoice(event.target.value)}>
                {voices.map(({ id, label }) => <option key={id} value={id}>{label}</option>)}
              </select>
            </div>
            <div className="field">
              <label className="field-label" htmlFor="tts-speed">speed</label>
              <div className="speed">
                <input id="tts-speed" type="range" min="0.5" max="2" step="0.1" value={speed} onChange={(event) => setSpeed(Number(event.target.value))} />
                <output htmlFor="tts-speed">{speed.toFixed(1)}×</output>
              </div>
            </div>
            <div className="field">
              <label className="field-label" htmlFor="tts-format">file</label>
              <select id="tts-format" className="select" value={format} onChange={(event) => setFormat(event.target.value as 'wav' | 'mp3')}>
                <option value="wav">wav</option>
                <option value="mp3">mp3</option>
              </select>
            </div>
          </div>

          <div className="form-actions">
            <button className="button primary" type="submit" disabled={!canSpeak}>{busy ? 'speaking…' : 'speak'}</button>
            <span className="keys"><kbd>{modifier}</kbd> + <kbd>enter</kbd></span>
          </div>
        </form>

        {/* Only phase changes go into the live regions; the elapsed time is visual only. */}
        <p className={`tts-status ${status.kind}`}>
          <span role="status">{status.kind === 'error' ? '' : status.message}</span>
          <span role="alert">{status.kind === 'error' ? status.message : ''}</span>
          <span aria-hidden="true">{elapsed}</span>
        </p>

        {audio && (
          <div className="tts-result">
            <audio ref={player} src={audio.url} controls preload="auto" />
            <a className="button" href={audio.url} download={`speech.${audio.format}`}>download {audio.format}</a>
          </div>
        )}
      </div>
    </main>
  )
}
