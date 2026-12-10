import { afterAll, describe, expect, test } from 'bun:test'
import { copyFile, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { MiniDocument, MiniNode, renderBoard, sanitizeExport } from '../src/boardRasterCli'
import { replaceGlobals } from './globals'
import { pressGlobals } from './press-window'

const root = resolve(import.meta.dir, '..')
const assets = resolve(root, '../services/board/src/nm_svc_board/assets/fonts')
const fontPath = join(assets, 'NotoSans-Regular-v2.015.ttf')
const common = {
  angle: 0, strokeColor: '#1e1e1e', backgroundColor: 'transparent', fillStyle: 'solid',
  strokeWidth: 2, strokeStyle: 'solid', roughness: 1, opacity: 100, groupIds: [],
  frameId: null, roundness: null, boundElements: [], locked: false,
}
const shape = (id: string, type: string, x: number, y: number, width: number, height: number, extra: Record<string, unknown> = {}) => ({
  ...common, id, type, x, y, width, height, seed: [...id].reduce((sum, value) => sum + value.charCodeAt(0), 1), ...extra,
})
const scene = [
  shape('rectangle', 'rectangle', 10, 10, 140, 80, { backgroundColor: '#e9ecef' }),
  shape('ellipse', 'ellipse', 210, 15, 120, 70),
  shape('diamond', 'diamond', 380, 10, 100, 85, { roundness: { type: 2 } }),
  shape('line', 'line', 20, 150, 120, 30, { points: [[0, 0], [120, 30]], lastCommittedPoint: null, startBinding: null, endBinding: null, startArrowhead: null, endArrowhead: null, elbowed: false }),
  shape('arrow', 'arrow', 190, 150, 120, 30, { points: [[0, 0], [120, 30]], lastCommittedPoint: null, startBinding: null, endBinding: null, startArrowhead: 'bar', endArrowhead: 'diamond', elbowed: false }),
  shape('freedraw', 'freedraw', 360, 150, 110, 30, { points: [[0, 0], [35, -20], [75, 30], [110, 5]], lastCommittedPoint: [110, 5], pressures: [0.18, 0.55, 0.92, 0.35], simulatePressure: false }),
  shape('text', 'text', 20, 235, 400, 40, { fontSize: 20, fontFamily: 5, text: 'Καλημέρα Привет 😀 </text><script>&xxe;', originalText: 'Καλημέρα Привет 😀 </text><script>&xxe;', textAlign: 'left', verticalAlign: 'top', containerId: null, autoResize: true, lineHeight: 1.25 }),
]
const input = (font_path = fontPath, overrides: Record<string, unknown> = {}) => new TextEncoder().encode(JSON.stringify({ elements: scene, font_path, scale: 1, ...overrides }))
const temporary: string[] = []
afterAll(async () => Promise.all(temporary.map(path => rm(path, { recursive: true, force: true }))))

describe('authoritative board export', () => {
  test('exports the canonical scene through Excalidraw and deterministic pinned resvg', async () => {
    const first = await renderBoard(input())
    const second = await renderBoard(input())
    expect(first.png.slice(0, 8)).toEqual(new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10]))
    expect(first.png).toEqual(second.png)
    expect(first.pixels).toEqual(second.pixels)
    expect(first.pixels.some((value, index) => index % 4 !== 3 && value !== 255)).toBe(true)
    expect(first.warnings).toEqual([{
      code: 'unsupported_glyphs',
      detail: 'image replaced 1 unsupported character; read exact text in the board element manifest',
      code_points: ['U+1F600'],
      replacement_count: 1,
    }])
    expect(first.svg).not.toContain('<script>')
    expect(first.svg).toContain('&lt;/text&gt;&lt;script&gt;&amp;xxe;')
  })

  // NM-203: bun runs every test file in one process. Whatever an earlier file left in the DOM globals, the export renders
  // the same PNG, and leaves every global it shims as it found it.
  const shimmed = ['window', 'document', 'navigator', 'location', 'devicePixelRatio', 'Element', 'HTMLElement', 'SVGElement', 'HTMLCanvasElement', 'FontFace', 'Path2D']
  let expected: Uint8Array | undefined
  test.each([
    ['no DOM globals', {}],
    ["press-window's window, which has no location (compositor, one-press, then raster with -t)", { window: pressGlobals.window }],
    ['no document (one-press at 8468e47 deleted it: compositor, one-press, then raster)', { document: undefined }],
    ["a test's own window and document", { window: { addEventListener() {} }, document: { querySelector: () => null } }],
  ])('renders after %s', async (_, globals) => {
    expected ??= (await renderBoard(input())).png
    const restore = replaceGlobals(globals)
    try {
      const before = shimmed.map(name => Object.getOwnPropertyDescriptor(globalThis, name))
      expect((await renderBoard(input())).png).toEqual(expected)
      shimmed.forEach((name, index) => expect(Object.getOwnPropertyDescriptor(globalThis, name)?.value, name).toBe(before[index]?.value))
    } finally {
      restore()
    }
  })

  test('the sole SVG sanitizer rejects active and external content', () => {
    const document = new MiniDocument()
    const unsafe = [
      Object.assign(new MiniNode(document, 'rect'), { attributes: new Map([['onload', 'alert(1)']]) }),
      Object.assign(new MiniNode(document, 'rect'), { attributes: new Map([['href', 'https://example.invalid']]) }),
      Object.assign(new MiniNode(document, 'rect'), { attributes: new Map([['fill', 'url(https://example.invalid/x)']]) }),
      new MiniNode(document, 'foreignObject'),
      new MiniNode(document, 'script'),
    ]
    for (const node of unsafe) expect(() => sanitizeExport(node)).toThrow('unsafe export')
  })

  test('importing the renderer leaves the caller fetch alone', () => {
    const child = Bun.spawnSync([process.execPath, '-e', `
      import assert from 'node:assert/strict'
      const originalFetch = globalThis.fetch
      await import('./src/boardRasterCli.ts')
      assert.equal(globalThis.fetch, originalFetch, 'renderer import must not replace caller fetch')
    `], { cwd: root, env: {} })
    expect(child.exitCode, child.stderr.toString()).toBe(0)
  })

  test('rejects malformed, oversized, and out-of-range transport input', async () => {
    await expect(renderBoard(new TextEncoder().encode('{'))).rejects.toThrow('valid UTF-8 JSON')
    await expect(renderBoard(input(fontPath, { scale: 3 }))).rejects.toThrow('input fields are invalid')
    await expect(renderBoard(input(fontPath, { extra: true }))).rejects.toThrow('input keys must be exactly')
    await expect(renderBoard(input(fontPath, { elements: [shape('oversized', 'rectangle', 0, 0, 3000, 3000)] }))).rejects.toThrow('raster dimensions exceed')
    await expect(renderBoard(new Uint8Array(4 * 1024 * 1024 + 1))).rejects.toThrow('input size is outside')
  })

  test('regenerates and verifies the pinned cmap and metrics manifest with stdlib', async () => {
    const verifier = Bun.spawn(['python3', join(assets, 'verify_font.py')], { stdout: 'pipe', stderr: 'pipe' })
    const [exitCode, stdout, stderr] = await Promise.all([verifier.exited, new Response(verifier.stdout).text(), new Response(verifier.stderr).text()])
    expect(exitCode, stderr).toBe(0)
    expect(stdout).toContain('62 cmap ranges, U+FFFD present')
  })

  test('rejects any corruption of the pinned font assets', async () => {
    const directory = await mkdtemp(join(tmpdir(), 'nm-board-font-'))
    temporary.push(directory)
    for (const name of ['NotoSans-Regular-v2.015.ttf', 'NotoSans-Regular-v2.015.metrics.json', 'OFL.txt']) await copyFile(join(assets, name), join(directory, name))
    const corruptFont = join(directory, 'NotoSans-Regular-v2.015.ttf')
    const bytes = new Uint8Array(await readFile(corruptFont))
    bytes[bytes.length - 1] ^= 1
    await writeFile(corruptFont, bytes)
    await expect(renderBoard(input(corruptFont))).rejects.toThrow('pinned font asset checksum mismatch')
  })

  test('the short-lived CLI owns network denial before reading input and writes only PNG to stdout', async () => {
    const directory = await mkdtemp(join(tmpdir(), 'nm-board-network-'))
    temporary.push(directory)
    const probe = join(directory, 'probe.mjs')
    await writeFile(probe, `
      import assert from 'node:assert/strict'
      const ambientFetch = () => { throw new Error('ambient fetch reached') }
      globalThis.fetch = ambientFetch
      const read = Bun.stdin.arrayBuffer.bind(Bun.stdin)
      Bun.stdin.arrayBuffer = () => {
        assert.equal(Reflect.set(globalThis, 'fetch', ambientFetch), false, 'CLI must own fetch denial')
        assert.throws(() => fetch('https://example.invalid'), /network is disabled/)
        return read()
      }
    `)
    const command = [process.execPath, '--preload', probe, 'src/boardRasterCli.ts']
    const child = Bun.spawn(command, { cwd: root, stdin: 'pipe', stdout: 'pipe', stderr: 'pipe', env: {} })
    child.stdin.write(input())
    child.stdin.end()
    const [exitCode, png, diagnostics] = await Promise.all([
      child.exited, new Response(child.stdout).arrayBuffer(), new Response(child.stderr).text(),
    ])
    expect(exitCode, diagnostics).toBe(0)
    expect(new Uint8Array(png).slice(0, 8)).toEqual(new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10]))
    expect(JSON.parse(diagnostics)).toEqual(expect.objectContaining({ warnings: expect.any(Array), width: expect.any(Number), height: expect.any(Number) }))

    const externalFill = 'url(https://example.invalid/fill)'
    const hostile = Bun.spawnSync(command, { cwd: root, env: {}, stdin: input(fontPath, {
      elements: [shape('external', 'rectangle', 0, 0, 50, 50, { backgroundColor: externalFill })],
    }) })
    expect(hostile.exitCode).toBe(1)
    expect(hostile.stdout.byteLength).toBe(0)
    expect(JSON.parse(hostile.stderr.toString())).toEqual({ error: 'render_unavailable', detail: `unsafe export URL: ${externalFill}` })
  })
})
