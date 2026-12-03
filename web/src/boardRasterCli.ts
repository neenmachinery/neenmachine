import { Resvg } from '@resvg/resvg-js'

declare const Bun: {
  stdin: { arrayBuffer(): Promise<ArrayBuffer> }
  file(path: string): { arrayBuffer(): Promise<ArrayBuffer>; text(): Promise<string> }
}
declare const process: { stdout: { write(value: Uint8Array): void }; exitCode?: number }

const MAX_INPUT_BYTES = 4 * 1024 * 1024
const MAX_OUTPUT_BYTES = 5 * 1024 * 1024
const MAX_DIMENSION = 2048
const MAX_PIXELS = 4_194_304
const FONT_SHA256 = '478c558ea716033cd60c03438f628dfa75694dcf6b5f6d505a2f05fd2b4f3823'
const LICENSE_SHA256 = 'cee9892f9f0cc8fe882c9e9537ee6a89621d86ee7ceaf70b02e2b2b1c25c061a'
const MANIFEST_SHA256 = '86dfff1c0dec715e405c5daeb37136e8a68405002b65f7fd1a16ec8167dae023'
const FONT_NAME = 'NotoSans-Regular-v2.015.ttf'
const MANIFEST_NAME = 'NotoSans-Regular-v2.015.metrics.json'

type RasterInput = { svg: string; width: number; height: number; font_path: string }
type Manifest = {
  family_name: string
  font_sha256: string
  license_sha256: string
  replacement_character: string
  cmap_ranges: [number, number][]
}
type Warning = {
  code: 'unsupported_glyphs'
  detail: string
  code_points: string[]
  code_point_count?: number
  replacement_count: number
}

async function sha256(value: ArrayBuffer | Uint8Array): Promise<string> {
  const bytes = value instanceof Uint8Array ? value : new Uint8Array(value)
  return [...new Uint8Array(await crypto.subtle.digest('SHA-256', new Uint8Array(bytes).buffer))]
    .map(byte => byte.toString(16).padStart(2, '0')).join('')
}

function sibling(path: string, name: string): string {
  const separator = path.lastIndexOf('/')
  if (separator < 0) throw new Error('font_path must be absolute')
  return `${path.slice(0, separator + 1)}${name}`
}

function parseInput(bytes: Uint8Array): RasterInput {
  if (bytes.byteLength === 0 || bytes.byteLength > MAX_INPUT_BYTES) throw new Error('input size is outside 1..4194304 bytes')
  let value: unknown
  try { value = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes)) }
  catch { throw new Error('input must be valid UTF-8 JSON') }
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('input must be an object')
  const input = value as Record<string, unknown>
  if (Object.keys(input).sort().join(',') !== 'font_path,height,svg,width') throw new Error('input keys must be exactly font_path, height, svg, width')
  if (typeof input.svg !== 'string' || typeof input.font_path !== 'string') throw new Error('svg and font_path must be strings')
  if (!Number.isInteger(input.width) || !Number.isInteger(input.height)) throw new Error('width and height must be integers')
  const width = input.width as number
  const height = input.height as number
  if (width < 1 || height < 1 || width > MAX_DIMENSION || height > MAX_DIMENSION || width * height > MAX_PIXELS) {
    throw new Error('raster dimensions exceed 2048 per side or 4194304 pixels')
  }
  if (!input.font_path.startsWith('/') || !input.font_path.endsWith(`/${FONT_NAME}`)) throw new Error(`font_path must end with /${FONT_NAME}`)
  if (new TextEncoder().encode(input.svg).byteLength > MAX_INPUT_BYTES) throw new Error('svg exceeds 4194304 bytes')
  return { svg: input.svg, width, height, font_path: input.font_path }
}

function decodeXmlText(value: string): string {
  if (/&(?!#x[0-9a-fA-F]+;|#[0-9]+;|amp;|lt;|gt;|quot;|apos;)/.test(value)) throw new Error('text has an unknown XML entity')
  return value.replace(/&(?:#x[0-9a-fA-F]+|#[0-9]+|amp|lt|gt|quot|apos);/g, entity => {
    if (entity === '&amp;') return '&'
    if (entity === '&lt;') return '<'
    if (entity === '&gt;') return '>'
    if (entity === '&quot;') return '"'
    if (entity === '&apos;') return "'"
    const hex = entity.startsWith('&#x')
    const scalar = Number.parseInt(entity.slice(hex ? 3 : 2, -1), hex ? 16 : 10)
    if (!Number.isInteger(scalar) || scalar > 0x10FFFF || scalar >= 0xD800 && scalar <= 0xDFFF) throw new Error('text has an invalid numeric entity')
    return String.fromCodePoint(scalar)
  })
}

function encodeXmlText(value: string): string {
  return value.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;')
}

function supported(scalar: number, ranges: [number, number][]): boolean {
  let low = 0
  let high = ranges.length - 1
  while (low <= high) {
    const middle = (low + high) >> 1
    const [start, end] = ranges[middle]
    if (scalar < start) high = middle - 1
    else if (scalar > end) low = middle + 1
    else return true
  }
  return false
}

function codePointLabel(value: number): string {
  return `U+${value.toString(16).toUpperCase().padStart(4, '0')}`
}

export function replaceUnsupportedSvgText(svg: string, ranges: [number, number][]): { svg: string; warnings: Warning[] } {
  if (!/^<svg\s[^>]*>[\s\S]*<\/svg>\s*$/.test(svg) || /<!|<\?|\b(?:href|src)\s*=|url\s*\(|\son[a-z]+\s*=/i.test(svg)) {
    throw new Error('svg is outside the safe internal contract')
  }
  const allowedTags = new Set(['svg', 'g', 'rect', 'ellipse', 'path', 'line', 'polyline', 'polygon', 'text'])
  const tags = [...svg.matchAll(/<\/?([A-Za-z][\w:-]*)\b/g)]
  if (tags.length > 10_000 || tags.some(match => !allowedTags.has(match[1]))) throw new Error('svg tag contract or count is invalid')
  const unsupported: number[] = []
  let replacementCount = 0
  let textCount = 0
  const output = svg.replace(/(<text\b[^>]*>)([^<]*)(<\/text>)/g, (_, open: string, text: string, close: string) => {
    textCount += 1
    if (!/\bfont-family=(?:"Noto Sans"|'Noto Sans')/.test(open)) throw new Error('every text node must use Noto Sans')
    const decoded = decodeXmlText(text).replaceAll('\t', '    ')
    let rendered = ''
    for (const scalarText of decoded) {
      const scalar = scalarText.codePointAt(0)!
      if (scalar === 0x0A || supported(scalar, ranges) && (scalar >= 0x20 || scalar === 0x0D)) rendered += scalarText
      else {
        rendered += '\uFFFD'
        unsupported.push(scalar)
        replacementCount += 1
      }
    }
    return `${open}${encodeXmlText(rendered)}${close}`
  })
  const remaining = output.replace(/<text\b[^>]*>[^<]*<\/text>/g, '')
  if (/<text\b/i.test(remaining)) throw new Error('text nodes may not contain markup')
  if (textCount === 0) throw new Error('svg must contain at least one text node')
  if (replacementCount === 0) return { svg: output, warnings: [] }
  const unique = [...new Set(unsupported)].sort((a, b) => a - b)
  const warning: Warning = {
    code: 'unsupported_glyphs',
    detail: `image replaced ${replacementCount} unsupported ${replacementCount === 1 ? 'character' : 'characters'}; read exact text in structure_text and human_summary.text_content`,
    code_points: unique.slice(0, 32).map(codePointLabel),
    replacement_count: replacementCount,
  }
  if (unique.length > 32) warning.code_point_count = unique.length
  return { svg: output, warnings: [warning] }
}

async function loadManifest(fontPath: string): Promise<Manifest> {
  const [font, license, manifestBytes] = await Promise.all([
    Bun.file(fontPath).arrayBuffer(),
    Bun.file(sibling(fontPath, 'OFL.txt')).arrayBuffer(),
    Bun.file(sibling(fontPath, MANIFEST_NAME)).arrayBuffer(),
  ]).catch(() => { throw new Error('pinned font assets are missing') })
  const hashes = await Promise.all([sha256(font), sha256(license), sha256(manifestBytes)])
  if (hashes[0] !== FONT_SHA256 || hashes[1] !== LICENSE_SHA256 || hashes[2] !== MANIFEST_SHA256) throw new Error('pinned font asset checksum mismatch')
  let manifest: Manifest
  try { manifest = JSON.parse(new TextDecoder().decode(manifestBytes)) }
  catch { throw new Error('font metrics manifest is malformed') }
  if (manifest.family_name !== 'Noto Sans' || manifest.font_sha256 !== FONT_SHA256 || manifest.license_sha256 !== LICENSE_SHA256 || manifest.replacement_character !== 'U+FFFD' || !Array.isArray(manifest.cmap_ranges)) {
    throw new Error('font metrics manifest facts mismatch')
  }
  let previous = -1
  for (const range of manifest.cmap_ranges) {
    if (!Array.isArray(range) || range.length !== 2 || !range.every(Number.isInteger) || range[0] < 0 || range[0] > range[1] || range[1] > 0x10FFFF || range[0] <= previous) throw new Error('font cmap ranges are invalid')
    previous = range[1]
  }
  if (!supported(0xFFFD, manifest.cmap_ranges)) throw new Error('font cmap is missing U+FFFD')
  return manifest
}

export function validateRasterOutput(png: Uint8Array, actualWidth: number, actualHeight: number, expectedWidth: number, expectedHeight: number): void {
  if (actualWidth !== expectedWidth || actualHeight !== expectedHeight) throw new Error('decoded dimensions differ from the request')
  if (png.byteLength > MAX_OUTPUT_BYTES || ![137, 80, 78, 71, 13, 10, 26, 10].every((byte, index) => png[index] === byte)) throw new Error('renderer output is not a bounded PNG')
}

export async function rasterize(inputBytes: Uint8Array): Promise<{ png: Uint8Array; warnings: Warning[]; pixels: Uint8Array }> {
  const input = parseInput(inputBytes)
  const manifest = await loadManifest(input.font_path)
  const replaced = replaceUnsupportedSvgText(input.svg, manifest.cmap_ranges)
  const renderer = new Resvg(replaced.svg, {
    fitTo: { mode: 'original' },
    font: { fontFiles: [input.font_path], loadSystemFonts: false, defaultFontFamily: 'Noto Sans' },
    logLevel: 'off',
  })
  if (renderer.width !== input.width || renderer.height !== input.height || renderer.width > MAX_DIMENSION || renderer.height > MAX_DIMENSION || renderer.width * renderer.height > MAX_PIXELS) {
    throw new Error('intrinsic SVG dimensions differ from the request or exceed raster limits')
  }
  const rendered = renderer.render()
  const png = new Uint8Array(rendered.asPng())
  validateRasterOutput(png, rendered.width, rendered.height, input.width, input.height)
  return { png, warnings: replaced.warnings, pixels: new Uint8Array(rendered.pixels) }
}

async function main(): Promise<void> {
  try {
    const result = await rasterize(new Uint8Array(await Bun.stdin.arrayBuffer()))
    console.error(JSON.stringify({ warnings: result.warnings }))
    process.stdout.write(result.png)
  } catch (error) {
    console.error(JSON.stringify({ error: 'render_unavailable', detail: error instanceof Error ? error.message : 'unknown raster failure' }))
    process.exitCode = 1
  }
}

if ((import.meta as ImportMeta & { main?: boolean }).main) await main()
