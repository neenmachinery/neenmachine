import { LayoutQualityError } from './boardCompositor'
import { BOARD_FONT_FAMILY } from './boardFontFamily'
import { Resvg } from '@resvg/resvg-js'

declare const Bun: {
  stdin: { arrayBuffer(): Promise<ArrayBuffer> }
  file(path: string): { arrayBuffer(): Promise<ArrayBuffer> }
}
declare const process: { argv: string[]; stdout: { write(value: Uint8Array): void }; exitCode?: number }

const MAX_INPUT_BYTES = 4 * 1024 * 1024
const MAX_OUTPUT_BYTES = 5 * 1024 * 1024
const MAX_DIMENSION = 2048
const MAX_PIXELS = 4_194_304
const FONT_SHA256 = '478c558ea716033cd60c03438f628dfa75694dcf6b5f6d505a2f05fd2b4f3823'
const LICENSE_SHA256 = 'cee9892f9f0cc8fe882c9e9537ee6a89621d86ee7ceaf70b02e2b2b1c25c061a'
const MANIFEST_SHA256 = '86dfff1c0dec715e405c5daeb37136e8a68405002b65f7fd1a16ec8167dae023'
const FONT_NAME = 'NotoSans-Regular-v2.015.ttf'
const MANIFEST_NAME = 'NotoSans-Regular-v2.015.metrics.json'
const EXPORT_PADDING = 48

const escapeText = (value: string) => value.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;')
const escapeAttribute = (value: string) => escapeText(value).replaceAll('"', '&quot;')

export class MiniNode {
  readonly ownerDocument: MiniDocument
  readonly nodeName: string
  readonly attributes = new Map<string, string>()
  readonly childNodes: MiniNode[] = []
  readonly style: Record<string, string> = {}
  private ownText = ''

  constructor(ownerDocument: MiniDocument, nodeName: string) { this.ownerDocument = ownerDocument; this.nodeName = nodeName }
  get id() { return this.attributes.get('id') ?? '' }
  set id(value: string) { this.setAttribute('id', value) }
  get textContent() { return this.ownText + this.childNodes.map(child => child.textContent).join('') }
  set textContent(value: string) { this.ownText = value; this.childNodes.length = 0 }
  get classList() { return { add: (...names: string[]) => this.setAttribute('class', [...new Set([...(this.attributes.get('class') ?? '').split(/\s+/).filter(Boolean), ...names])].join(' ')) } }
  appendChild<T extends MiniNode>(child: T): T { this.childNodes.push(child); return child }
  append(...children: MiniNode[]): void { this.childNodes.push(...children) }
  prepend<T extends MiniNode>(child: T): void { this.childNodes.unshift(child) }
  setAttribute(name: string, value: unknown): void { this.attributes.set(name, String(value)) }
  setAttributeNS(_namespace: string, name: string, value: unknown): void { this.setAttribute(name, value) }
  querySelector(selector: string): MiniNode | null {
    const matches = (node: MiniNode) => selector.startsWith('#') ? node.id === selector.slice(1) : node.nodeName === selector
    for (const child of this.childNodes) {
      if (matches(child)) return child
      const nested = child.querySelector(selector)
      if (nested) return nested
    }
    return null
  }
  ownTextContent(): string { return this.ownText }
}

class MiniCanvas extends MiniNode {
  getContext() { return { font: '', measureText: (text: string) => ({ width: [...text].length * 10 }) } }
}

export class MiniDocument {
  readonly body = new MiniNode(this, 'body')
  readonly head = new MiniNode(this, 'head')
  readonly fonts = { ready: Promise.resolve(), check: () => true }
  createElement(name: string): MiniNode { return name === 'canvas' ? new MiniCanvas(this, name) : new MiniNode(this, name) }
  createElementNS(_namespace: string, name: string): MiniNode { return this.createElement(name) }
  createTextNode(text: string): MiniNode { const node = new MiniNode(this, '#text'); node.textContent = text; return node }
  createComment(text: string): MiniNode { const node = new MiniNode(this, '#comment'); node.textContent = text; return node }
}

// The renderer owns these globals only while it renders, then puts back exactly what was there: tests share one
// process, so a shim left installed (or one another test replaced) would break whichever file runs next.
const domShim: Record<string, unknown> = {
  window: globalThis,
  navigator: { platform: 'Bun', userAgent: 'Bun' },
  document: new MiniDocument(),
  location: { origin: 'http://localhost', href: 'http://localhost/' },
  devicePixelRatio: 1,
  Element: MiniNode,
  HTMLElement: MiniNode,
  SVGElement: MiniNode,
  HTMLCanvasElement: MiniCanvas,
  FontFace: class { family: string; constructor(family: string) { this.family = family } load() { return Promise.resolve(this) } },
  Path2D: class { constructor(_path?: string) {} },
}
// Overlapping renders share one install: the first in installs, the last out restores.
let rendering = 0
let restoreDom = () => {}
async function withDom<T>(render: () => Promise<T>): Promise<T> {
  if (rendering++ === 0) {
    const saved = Object.keys(domShim).map(name => [name, Object.getOwnPropertyDescriptor(globalThis, name)] as const)
    for (const [name, value] of Object.entries(domShim)) Object.defineProperty(globalThis, name, { configurable: true, enumerable: true, writable: true, value })
    restoreDom = () => {
      for (const [name, descriptor] of saved) {
        if (descriptor) Object.defineProperty(globalThis, name, descriptor)
        else Reflect.deleteProperty(globalThis, name)
      }
    }
  }
  try { return await render() }
  finally { if (--rendering === 0) restoreDom() }
}

const allowedTags = new Set(['svg', 'defs', 'clipPath', 'mask', 'g', 'rect', 'ellipse', 'path', 'text'])
const allowedAttributes = new Set([
  'version', 'xmlns', 'viewBox', 'width', 'height', 'id', 'clip-path', 'mask', 'd', 'direction',
  'dominant-baseline', 'fill', 'fill-rule', 'font-family', 'font-size', 'opacity', 'rx', 'ry',
  'stroke', 'stroke-dasharray', 'stroke-linecap', 'stroke-opacity', 'fill-opacity', 'stroke-width', 'text-anchor',
  'transform', 'x', 'y',
])
const localReference = /^url\(#[A-Za-z0-9_-]{1,64}\)$/

export function sanitizeExport(node: MiniNode): string {
  if (node.nodeName === '#comment' || node.nodeName === 'metadata' || node.nodeName === 'style') return ''
  if (node.nodeName === '#text') return escapeText(node.textContent)
  if (!allowedTags.has(node.nodeName)) throw new Error(`unsafe export tag: ${node.nodeName}`)
  const attributes = new Map(node.attributes)
  attributes.delete('class')
  attributes.delete('style')
  if (node.nodeName === 'text') attributes.set('font-family', 'Noto Sans')
  for (const [name, value] of attributes) {
    if (!allowedAttributes.has(name) || /^on/i.test(name) || [...value].some(character => character.codePointAt(0)! < 32)) throw new Error(`unsafe export attribute: ${name}`)
    if (/url\s*\(/i.test(value) && !localReference.test(value)) throw new Error(`unsafe export URL: ${value}`)
    if (/javascript:|data:|https?:|file:/i.test(value) && !(name === 'xmlns' && value === 'http://www.w3.org/2000/svg')) throw new Error(`unsafe export value: ${value}`)
  }
  const serializedAttributes = [...attributes].map(([name, value]) => ` ${name}="${escapeAttribute(value)}"`).join('')
  return `<${node.nodeName}${serializedAttributes}>${escapeText(node.ownTextContent())}${node.childNodes.map(sanitizeExport).join('')}</${node.nodeName}>`
}

type BoardInput = { elements: Record<string, unknown>[]; font_path: string; scale: 0.5 | 1 | 2 }
type Manifest = { family_name: string; font_sha256: string; license_sha256: string; replacement_character: string; cmap_ranges: [number, number][] }
type Warning = { code: 'unsupported_glyphs'; detail: string; code_points: string[]; code_point_count?: number; replacement_count: number }

async function sha256(value: ArrayBuffer | Uint8Array): Promise<string> {
  const bytes = value instanceof Uint8Array ? value : new Uint8Array(value)
  return [...new Uint8Array(await crypto.subtle.digest('SHA-256', new Uint8Array(bytes).buffer))].map(byte => byte.toString(16).padStart(2, '0')).join('')
}

function sibling(path: string, name: string): string {
  const separator = path.lastIndexOf('/')
  if (separator < 0) throw new Error('font_path must be absolute')
  return `${path.slice(0, separator + 1)}${name}`
}

function parseInput(bytes: Uint8Array): BoardInput {
  if (bytes.byteLength === 0 || bytes.byteLength > MAX_INPUT_BYTES) throw new Error('input size is outside 1..4194304 bytes')
  let value: unknown
  try { value = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes)) }
  catch { throw new Error('input must be valid UTF-8 JSON') }
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('input must be an object')
  const input = value as Record<string, unknown>
  if (Object.keys(input).sort().join(',') !== 'elements,font_path,scale') throw new Error('input keys must be exactly elements, font_path, scale')
  if (!Array.isArray(input.elements) || typeof input.font_path !== 'string' || ![0.5, 1, 2].includes(input.scale as number)) throw new Error('input fields are invalid')
  if (!input.font_path.startsWith('/') || !input.font_path.endsWith(`/${FONT_NAME}`)) throw new Error(`font_path must end with /${FONT_NAME}`)
  return input as BoardInput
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

function supported(scalar: number, ranges: [number, number][]): boolean {
  let low = 0; let high = ranges.length - 1
  while (low <= high) {
    const middle = (low + high) >> 1
    const [start, end] = ranges[middle]
    if (scalar < start) high = middle - 1
    else if (scalar > end) low = middle + 1
    else return true
  }
  return false
}

function replaceUnsupportedSvgText(svg: string, ranges: [number, number][]): { svg: string; warnings: Warning[] } {
  const unsupported: number[] = []
  let replacementCount = 0
  const output = svg.replace(/(<text\b[^>]*>)([^<]*)(<\/text>)/g, (_, open: string, text: string, close: string) => {
    if (!/\bfont-family=(?:"Noto Sans"|'Noto Sans')/.test(open)) throw new Error('every text node must use Noto Sans')
    let rendered = ''
    for (const scalarText of decodeXmlText(text).replaceAll('\t', '    ')) {
      const scalar = scalarText.codePointAt(0)!
      if (scalar === 0x0A || supported(scalar, ranges) && scalar >= 0x20) rendered += scalarText
      else { rendered += '\uFFFD'; unsupported.push(scalar); replacementCount += 1 }
    }
    return `${open}${escapeText(rendered)}${close}`
  })
  if (/<text\b[^>]*>[^<]*</i.test(output.replace(/<text\b[^>]*>[^<]*<\/text>/g, ''))) throw new Error('text nodes may not contain markup')
  if (replacementCount === 0) return { svg: output, warnings: [] }
  const unique = [...new Set(unsupported)].sort((a, b) => a - b)
  const warning: Warning = {
    code: 'unsupported_glyphs',
    detail: `image replaced ${replacementCount} unsupported ${replacementCount === 1 ? 'character' : 'characters'}; read exact text in the board element manifest`,
    code_points: unique.slice(0, 32).map(value => `U+${value.toString(16).toUpperCase().padStart(4, '0')}`),
    replacement_count: replacementCount,
  }
  if (unique.length > 32) warning.code_point_count = unique.length
  return { svg: output, warnings: [warning] }
}

async function loadManifest(fontPath: string): Promise<Manifest> {
  const [font, license, manifestBytes] = await Promise.all([
    Bun.file(fontPath).arrayBuffer(), Bun.file(sibling(fontPath, 'OFL.txt')).arrayBuffer(), Bun.file(sibling(fontPath, MANIFEST_NAME)).arrayBuffer(),
  ]).catch(() => { throw new Error('pinned font assets are missing') })
  const hashes = await Promise.all([sha256(font), sha256(license), sha256(manifestBytes)])
  if (hashes[0] !== FONT_SHA256 || hashes[1] !== LICENSE_SHA256 || hashes[2] !== MANIFEST_SHA256) throw new Error('pinned font asset checksum mismatch')
  let manifest: Manifest
  try { manifest = JSON.parse(new TextDecoder().decode(manifestBytes)) }
  catch { throw new Error('font metrics manifest is malformed') }
  if (manifest.family_name !== 'Noto Sans' || manifest.font_sha256 !== FONT_SHA256 || manifest.license_sha256 !== LICENSE_SHA256 || manifest.replacement_character !== 'U+FFFD' || !Array.isArray(manifest.cmap_ranges)) throw new Error('font metrics manifest facts mismatch')
  let previous = -1
  for (const range of manifest.cmap_ranges) {
    if (!Array.isArray(range) || range.length !== 2 || !range.every(Number.isInteger) || range[0] < 0 || range[0] > range[1] || range[1] > 0x10FFFF || range[0] <= previous) throw new Error('font cmap ranges are invalid')
    previous = range[1]
  }
  if (!supported(0xFFFD, manifest.cmap_ranges)) throw new Error('font cmap is missing U+FFFD')
  return manifest
}

function validateDimensions(width: number, height: number): void {
  if (width < 1 || height < 1 || width > MAX_DIMENSION || height > MAX_DIMENSION || width * height > MAX_PIXELS) throw new Error('raster dimensions exceed 2048 per side or 4194304 pixels')
}

function validateRasterOutput(png: Uint8Array, width: number, height: number): void {
  validateDimensions(width, height)
  if (png.byteLength > MAX_OUTPUT_BYTES || ![137, 80, 78, 71, 13, 10, 26, 10].every((byte, index) => png[index] === byte)) throw new Error('renderer output is not a bounded PNG')
}

type Rendered = { png: Uint8Array; warnings: Warning[]; pixels: Uint8Array; width: number; height: number; svg: string }
export const renderBoard = (inputBytes: Uint8Array, checkCandidate: boolean | string[] = false): Promise<Rendered> =>
  withDom(() => render(inputBytes, checkCandidate))

async function render(inputBytes: Uint8Array, checkCandidate: boolean | string[]): Promise<Rendered> {
  const input = parseInput(inputBytes)
  const manifest = await loadManifest(input.font_path)
  const excalidraw = await import('@excalidraw/excalidraw')
  Object.assign(excalidraw.FONT_FAMILY, { 'Noto Sans': BOARD_FONT_FAMILY })
  const svgNode = await excalidraw.exportToSvg({
    elements: input.elements as never,
    appState: { exportBackground: true, viewBackgroundColor: '#ffffff', exportScale: input.scale, exportEmbedScene: false, frameRendering: { enabled: true, name: true, outline: true, clip: true } },
    files: {}, exportPadding: EXPORT_PADDING, skipInliningFonts: true,
  }) as unknown as MiniNode
  const width = Math.ceil(Number(svgNode.attributes.get('width')))
  const height = Math.ceil(Number(svgNode.attributes.get('height')))
  if (!Number.isFinite(width) || !Number.isFinite(height)) throw new Error('export dimensions are invalid')
  validateDimensions(width, height)
  svgNode.setAttribute('width', width)
  svgNode.setAttribute('height', height)
  const serialized = sanitizeExport(svgNode)
  if (new TextEncoder().encode(serialized).byteLength > MAX_INPUT_BYTES) throw new Error('export SVG exceeds 4194304 bytes')
  const withoutNamespace = serialized.replace(' xmlns="http://www.w3.org/2000/svg"', '')
  if (/<!|<\?|<script|<foreignObject|\son[a-z]+=|\b(?:href|src)=|https?:|file:|data:/i.test(withoutNamespace)) throw new Error('unsafe content survived export sanitizer')
  const replaced = replaceUnsupportedSvgText(serialized, manifest.cmap_ranges)
  const options = {
    fitTo: { mode: 'original' as const },
    font: { fontFiles: [input.font_path], loadSystemFonts: false, defaultFontFamily: 'Noto Sans' },
    logLevel: 'off' as const,
  }
  if (checkCandidate) {
    const labels = input.elements.filter(e => (checkCandidate === true || checkCandidate.includes(String(e.id))) && e.type === 'text' && e.fontFamily === BOARD_FONT_FAMILY && e.containerId)
    const metrics = []
    for (const label of labels) {
      const owner = input.elements.find(e => e.id === label.containerId)!
      const sample = await excalidraw.exportToSvg({ elements: [{ ...label, containerId: null, frameId: null }] as never, files: {}, skipInliningFonts: true }) as unknown as MiniNode
      const lines = sanitizeExport(sample).match(/<text\b[^>]*>[^<]*<\/text>/g) ?? []
      const ink = new Resvg(replaceUnsupportedSvgText(`<svg xmlns="http://www.w3.org/2000/svg" width="1024" height="1024"><g transform="translate(64 64)">${lines.join('')}</g></svg>`, manifest.cmap_ranges).svg, options).innerBBox()
      if (!ink) continue
      const [x, y, width, height] = [label.x, label.y, owner.width, owner.height] as number[]
      const left = x + ink.x - 64 - (owner.x as number), top = y + ink.y - 64 - (owner.y as number)
      const inset = owner.type === 'ellipse' ? (1 - Math.SQRT1_2) / 2 : owner.type === 'diamond' ? .25 : 0
      const horizontal = Math.min(left, width - left - ink.width) - width * inset
      const vertical = Math.min(top, height - top - ink.height) - height * inset
      for (const [metric, actual] of [['rendered_ink_horizontal_padding_px', horizontal], ['rendered_ink_vertical_padding_px', vertical]] as const) {
        if (actual < 0) metrics.push({ metric, ids: [String(label.id), String(owner.id)], actual, minimum: 0 })
      }
    }
    if (metrics.length) throw new LayoutQualityError(metrics, 'split the label or use a larger card')
  }
  const renderer = new Resvg(replaced.svg, options)
  if (renderer.width !== width || renderer.height !== height) throw new Error('intrinsic SVG dimensions differ from the export')
  const rendered = renderer.render()
  const png = new Uint8Array(rendered.asPng())
  validateRasterOutput(png, rendered.width, rendered.height)
  return { png, warnings: replaced.warnings, pixels: new Uint8Array(rendered.pixels), width, height, svg: replaced.svg }
}

async function main(): Promise<void> {
  try {
    // Only the dedicated renderer process owns this guard.
    Object.defineProperty(globalThis, 'fetch', {
      value: () => { throw new Error('network is disabled in the board renderer') },
      writable: false,
      configurable: false,
    })
    const result = await renderBoard(new Uint8Array(await Bun.stdin.arrayBuffer()), process.argv[2] === 'check-candidate' ? (process.argv[3] ? JSON.parse(process.argv[3]) as string[] : true) : false)
    console.error(JSON.stringify({ warnings: result.warnings, width: result.width, height: result.height }))
    process.stdout.write(result.png)
  } catch (error) {
    if (error instanceof LayoutQualityError) {
      console.error(JSON.stringify({ quality: { metrics: error.metrics, fix: error.fix } }))
      return
    }
    console.error(JSON.stringify({ error: 'render_unavailable', detail: error instanceof Error ? error.message : 'unknown raster failure' }))
    process.exitCode = 1
  }
}

if ((import.meta as ImportMeta & { main?: boolean }).main) await main()
