import { afterAll, describe, expect, test } from 'bun:test'
import { copyFile, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { MiniDocument, MiniNode, renderBoard, sanitizeExport } from '../src/boardRasterCli'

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
      detail: 'image replaced 1 unsupported character; read exact text in structure_text and human_summary.text_content',
      code_points: ['U+1F600'],
      replacement_count: 1,
    }])
    expect(first.svg).not.toContain('<script>')
    expect(first.svg).toContain('&lt;/text&gt;&lt;script&gt;&amp;xxe;')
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
    expect(() => fetch('https://example.invalid')).toThrow('network is disabled')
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

  test('the fixed short-lived CLI writes only PNG to stdout and diagnostics to stderr', async () => {
    const child = Bun.spawn([process.execPath, 'src/boardRasterCli.ts'], { cwd: root, stdin: 'pipe', stdout: 'pipe', stderr: 'pipe', env: {} })
    child.stdin.write(input())
    child.stdin.end()
    const [exitCode, png, diagnostics] = await Promise.all([
      child.exited, new Response(child.stdout).arrayBuffer(), new Response(child.stderr).text(),
    ])
    expect(exitCode).toBe(0)
    expect(new Uint8Array(png).slice(0, 8)).toEqual(new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10]))
    expect(JSON.parse(diagnostics)).toEqual(expect.objectContaining({ warnings: expect.any(Array), width: expect.any(Number), height: expect.any(Number) }))
  })
})
