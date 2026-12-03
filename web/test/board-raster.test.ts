import { afterAll, describe, expect, test } from 'bun:test'
import { copyFile, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { rasterize, replaceUnsupportedSvgText, validateRasterOutput } from '../src/boardRasterCli'

const root = resolve(import.meta.dir, '..')
const assets = resolve(root, '../services/board/src/nm_svc_board/assets/fonts')
const fontPath = join(assets, 'NotoSans-Regular-v2.015.ttf')
const svg = '<svg xmlns="http://www.w3.org/2000/svg" width="320" height="120" viewBox="0 0 320 120"><rect width="320" height="120" fill="white"/><text x="16" y="45" font-family="Noto Sans" font-size="22" fill="#111">Hello Καλημέρα Привет café café 😀</text><text x="16" y="82" font-family="Noto Sans" font-size="18" fill="#111">exact emoji stays outside image: 😀</text></svg>'
const input = (font_path = fontPath, overrides: Record<string, unknown> = {}) => new TextEncoder().encode(JSON.stringify({ svg, width: 320, height: 120, font_path, ...overrides }))
const temporary: string[] = []
afterAll(async () => Promise.all(temporary.map(path => rm(path, { recursive: true, force: true }))))

describe('board raster proof', () => {
  test('renders pinned dimensions and deterministic decoded RGBA', async () => {
    const result = await rasterize(input())
    expect(result.png.slice(0, 8)).toEqual(new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10]))
    expect(result.pixels.byteLength).toBe(320 * 120 * 4)
    expect(new Bun.CryptoHasher('sha256').update(result.pixels).digest('hex')).toBe('41665bf69b70a5556c2c2f99c4e7711dcf95621e4ae85cf9e33c78020bc105a8')
    expect(result.warnings).toEqual([{
      code: 'unsupported_glyphs',
      detail: 'image replaced 2 unsupported characters; read exact text in structure_text and human_summary.text_content',
      code_points: ['U+1F600'],
      replacement_count: 2,
    }])
  })

  test('keeps original unsupported scalars out of diagnostics while replacing positions', () => {
    const replaced = replaceUnsupportedSvgText(svg, [[0x20, 0x7e], [0xfffd, 0xfffd]])
    expect(replaced.svg).not.toContain('😀')
    expect(replaced.svg.match(/�/g)).toHaveLength(18)
    expect(svg).toContain('exact emoji stays outside image: 😀')
    expect(JSON.stringify(replaced.warnings)).not.toContain('exact emoji')
    expect(replaced.warnings[0]?.code_points).toEqual(['U+00E9', 'U+0301', 'U+039A', 'U+03AD', 'U+03B1', 'U+03B7', 'U+03BB', 'U+03BC', 'U+03C1', 'U+041F', 'U+0432', 'U+0435', 'U+0438', 'U+0440', 'U+0442', 'U+1F600'])
  })

  test('rejects malformed and out-of-bounds input before rendering', async () => {
    await expect(rasterize(new TextEncoder().encode('{'))).rejects.toThrow('valid UTF-8 JSON')
    await expect(rasterize(input(fontPath, { width: 2049 }))).rejects.toThrow('raster dimensions exceed')
    await expect(rasterize(input(fontPath, { extra: true }))).rejects.toThrow('input keys must be exactly')
    await expect(rasterize(input(fontPath, { svg: '<svg><script/></svg>' }))).rejects.toThrow('safe internal contract')
    await expect(rasterize(input(fontPath, { svg: `<svg xmlns="http://www.w3.org/2000/svg">${'<rect/>'.repeat(10_001)}<text font-family="Noto Sans">ok</text></svg>` }))).rejects.toThrow('tag contract or count')
    await expect(rasterize(new Uint8Array(4 * 1024 * 1024 + 1))).rejects.toThrow('input size is outside')
  })

  test('rejects oversized intrinsic SVG dimensions before rendering', async () => {
    const intrinsic = (width: number, height: number) => svg.replace('width="320" height="120"', `width="${width}" height="${height}"`)
    await expect(rasterize(input(fontPath, { svg: intrinsic(2049, 2049), width: 1, height: 1 }))).rejects.toThrow('intrinsic SVG dimensions differ from the request or exceed raster limits')
    await expect(rasterize(input(fontPath, { svg: intrinsic(100_000, 100_000), width: 1, height: 1 }))).rejects.toThrow('intrinsic SVG dimensions differ from the request or exceed raster limits')
  })

  test('rejects invalid, wrong-size, and oversized renderer output', () => {
    expect(() => validateRasterOutput(new Uint8Array(8), 1, 1, 1, 1)).toThrow('bounded PNG')
    const signature = new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])
    expect(() => validateRasterOutput(signature, 2, 1, 1, 1)).toThrow('decoded dimensions differ')
    const oversized = new Uint8Array(5 * 1024 * 1024 + 1)
    oversized.set(signature)
    expect(() => validateRasterOutput(oversized, 1, 1, 1, 1)).toThrow('bounded PNG')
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
    await expect(rasterize(input(corruptFont))).rejects.toThrow('pinned font asset checksum mismatch')
  })

  test('the fixed short-lived CLI writes only PNG to stdout and warning JSON to stderr', async () => {
    const child = Bun.spawn([process.execPath, 'src/boardRasterCli.ts'], { cwd: root, stdin: 'pipe', stdout: 'pipe', stderr: 'pipe', env: {} })
    child.stdin.write(input())
    child.stdin.end()
    const [exitCode, png, diagnostics] = await Promise.all([
      child.exited,
      new Response(child.stdout).arrayBuffer(),
      new Response(child.stderr).text(),
    ])
    expect(exitCode).toBe(0)
    expect(new Uint8Array(png).slice(0, 8)).toEqual(new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10]))
    expect(JSON.parse(diagnostics)).toEqual({ warnings: [{
      code: 'unsupported_glyphs',
      detail: 'image replaced 2 unsupported characters; read exact text in structure_text and human_summary.text_content',
      code_points: ['U+1F600'],
      replacement_count: 2,
    }] })
  })
})
