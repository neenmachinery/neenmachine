import React, { useCallback, useMemo, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { Excalidraw, convertToExcalidrawElements } from '@excalidraw/excalidraw'
import type { ExcalidrawImperativeAPI } from '@excalidraw/excalidraw/types'
import '@excalidraw/excalidraw/index.css'
import { blockedProofInputs, saveProofRequest } from '../../src/boardScene'

const group = 'proof-group'
const generated = convertToExcalidrawElements([
  { type: 'rectangle', id: 'bound-shape', x: 80, y: 90, width: 190, height: 100, backgroundColor: '#e9ecef', label: { text: 'Bound text' } },
  { type: 'ellipse', id: 'arrow-target', x: 410, y: 105, width: 150, height: 80, backgroundColor: '#f8f9fa' },
  { type: 'arrow', id: 'bound-arrow', x: 270, y: 140, start: { id: 'bound-shape' }, end: { id: 'arrow-target' }, seed: 303 },
  { type: 'rectangle', id: 'overlap-back', x: 115, y: 255, width: 190, height: 105, backgroundColor: '#ff8787', seed: 404 },
  { type: 'rectangle', id: 'overlap-front', x: 205, y: 300, width: 190, height: 105, backgroundColor: '#74c0fc', seed: 505 },
  { type: 'line', id: 'freehand-source', x: 425, y: 280, points: [[0, 0], [35, -25], [70, 25], [110, -5]], seed: 606 },
  { type: 'frame', id: 'proof-frame', children: ['bound-shape', 'arrow-target', 'bound-arrow', 'overlap-back', 'overlap-front', 'freehand-source'], name: 'Canonical subset' },
], { regenerateIds: false }) as unknown as Record<string, unknown>[]

const fixture: Record<string, unknown>[] = generated.map((element): Record<string, unknown> => {
  if (element.id === 'bound-shape') return { ...element, boundElements: [{ type: 'text', id: 'bound-text' }, { id: 'bound-arrow', type: 'arrow' }] }
  if (element.type === 'text' && element.containerId === 'bound-shape') return { ...element, id: 'bound-text', boundElements: [] }
  if (element.id === 'bound-arrow') return { ...element, x: 270.5, width: 99, points: [[0, 0], [99, 0]], boundElements: [] }
  if (element.id === 'overlap-back' || element.id === 'overlap-front') return { ...element, groupIds: [group], boundElements: [] }
  if (element.id !== 'freehand-source') return { ...element, boundElements: element.boundElements ?? [] }
  const { startBinding, endBinding, startArrowhead, endArrowhead, elbowed, ...freehand } = element
  void startBinding; void endBinding; void startArrowhead; void endArrowhead; void elbowed
  return {
    ...freehand,
    id: 'pressure-stroke',
    type: 'freedraw',
    points: [[0, 0], [35, -25], [70, 25], [110, -5]],
    pressures: [0.18, 0.55, 0.92, 0.35],
    simulatePressure: false,
    lastCommittedPoint: null,
    boundElements: [],
  }
})

const initialCanonical = saveProofRequest({ human_scene: fixture })

type ProofWindow = Window & typeof globalThis & {
  boardProof?: {
    saveReload(): Promise<void>
    result(): unknown
    blocked(): unknown
    actionState(): unknown
  }
}

function App() {
  const [phase, setPhase] = useState<'before' | 'after'>('before')
  const [saved, setSaved] = useState<Record<string, unknown>[]>(initialCanonical)
  const [api, setApi] = useState<ExcalidrawImperativeAPI | null>(null)
  const [after, setAfter] = useState<Record<string, unknown>[] | null>(null)
  const [error, setError] = useState('')
  const initialData = useMemo(() => ({ elements: phase === 'before' ? initialCanonical : saved, appState: { viewBackgroundColor: '#ffffff' } }), [phase, saved])
  const captureApi = useCallback((next: ExcalidrawImperativeAPI) => {
    setApi(next)
    requestAnimationFrame(() => next.scrollToContent(next.getSceneElements(), { fitToContent: true, animate: false, duration: 0 }))
  }, [])

  const saveReload = useCallback(async () => {
    if (!api) throw new Error('canvas api is not ready')
    const canonical = saveProofRequest({ human_scene: api.getSceneElements() })
    setSaved(canonical)
    setApi(null)
    setPhase('after')
  }, [api])

  React.useEffect(() => {
    if (phase !== 'after' || !api) return
    const timer = window.setTimeout(() => {
      try { setAfter(saveProofRequest({ human_scene: api.getSceneElements() })) }
      catch (reason) { setError(reason instanceof Error ? reason.message : String(reason)) }
    }, 200)
    return () => window.clearTimeout(timer)
  }, [phase, api])

  React.useEffect(() => {
    const windowWithProof = window as ProofWindow
    windowWithProof.boardProof = {
      saveReload,
      result: () => ({ phase, initial: initialCanonical, saved, after, error }),
      actionState: () => ({
        activeTool: api?.getAppState().activeTool.type ?? null,
        ids: api?.getSceneElements().map(element => element.id) ?? [],
        types: api?.getSceneElements().map(element => element.type) ?? [],
      }),
      blocked: () => blockedProofInputs.map(candidate => {
        try {
          saveProofRequest({ human_scene: [{ ...initialCanonical[0], ...candidate }] })
          return { id: candidate.id, rejected: false }
        } catch (reason) {
          return { id: candidate.id, rejected: true, reason: reason instanceof Error ? reason.message : String(reason) }
        }
      }),
    }
    return () => { delete windowWithProof.boardProof }
  }, [phase, saved, after, error, saveReload, api])

  const blockUnsupportedShortcut = (event: React.KeyboardEvent) => {
    if (event.key === '9' || event.key === '0' || ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k')) {
      event.preventDefault()
      event.stopPropagation()
    }
  }

  return <main>
    <header>
      <div><strong>board fidelity proof</strong><span>canonical ordered subset · {phase}</span></div>
      <button type="button" onClick={() => void saveReload()} disabled={!api || phase === 'after'}>save and reload</button>
    </header>
    <section aria-label={`${phase} canvas`} onKeyDownCapture={blockUnsupportedShortcut}>
      <Excalidraw
        key={phase}
        excalidrawAPI={captureApi}
        initialData={initialData as never}
        autoFocus
        UIOptions={{ tools: { image: false }, canvasActions: { loadScene: false, saveToActiveFile: false, export: false, saveAsImage: false } }}
        validateEmbeddable={() => false}
      />
    </section>
    <output data-phase={phase}>{error || (phase === 'after' && after ? 'round trip complete' : 'ready')}</output>
  </main>
}

const style = document.createElement('style')
style.textContent = `
  * { box-sizing: border-box; }
  html, body, #root { width: 100%; height: 100%; margin: 0; }
  body { background: #f4f4f3; color: #1f2023; font: 14px/1.4 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }
  main { display: grid; grid-template-rows: 52px minmax(0, 1fr) 28px; width: 100%; height: 100%; padding: 14px; gap: 8px; }
  header { display: flex; align-items: center; justify-content: space-between; border: 1px solid #c9c9c7; border-radius: 4px; padding: 8px 10px; background: #fff; }
  header div { display: flex; gap: 12px; align-items: baseline; }
  header span, output { color: #62656c; }
  button { min-height: 32px; border: 1px solid #777; border-radius: 4px; padding: 0 12px; color: #fff; background: #202124; font: inherit; }
  button:disabled { opacity: .45; }
  section { min-height: 0; overflow: hidden; border: 1px solid #9b9b98; border-radius: 4px; background: white; }
  section label[title="Library"] { display: none; }
  output { padding: 4px; font-size: 12px; }
`
document.head.append(style)

createRoot(document.getElementById('root')!).render(<App />)
