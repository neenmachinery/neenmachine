import assert from 'node:assert/strict'
import { extname } from 'node:path'
import rehypeRaw from 'rehype-raw'
import { parseAst } from 'vite'

const htmlTree = rehypeRaw()
const javascript = ['text/javascript', 'application/javascript', 'text/ecmascript', 'application/ecmascript']
const mime = {
  '.js': javascript, '.mjs': javascript, '.css': ['text/css'], '.html': ['text/html'],
  '.webmanifest': ['application/manifest+json', 'application/json'], '.json': ['application/json'],
  '.png': ['image/png'], '.svg': ['image/svg+xml'], '.ico': ['image/x-icon', 'image/vnd.microsoft.icon'],
  '.jpg': ['image/jpeg'], '.jpeg': ['image/jpeg'], '.webp': ['image/webp'], '.avif': ['image/avif'],
  '.gif': ['image/gif'], '.woff': ['font/woff'], '.woff2': ['font/woff2'], '.wasm': ['application/wasm'],
}

export const staticType = (path) => mime[extname(path)]?.[0] ?? 'application/octet-stream'
const responseType = (res) => res.headers.get('content-type')?.split(';')[0].trim().toLowerCase()

export function safeURL(ref, base) {
  // Generated output uses plain paths. Reject ambiguous encodings before URL normalizes them.
  assert.ok(typeof ref === 'string' && /^[A-Za-z0-9._~:/-]+(?:\?[A-Za-z0-9._~=&-]+)?$(?![\s\S])/.test(ref) &&
    !ref.startsWith('//') && !ref.split('?')[0].split('/').includes('..'), 'unsafe asset URL')
  const url = new URL(ref, base)
  assert.equal(url.origin, base.origin, 'cross-origin asset URL')
  assert.ok(!ref.includes(':') || ref.startsWith(`${url.origin}/`), 'unsafe absolute asset URL')
  assert.ok(!url.pathname.includes('//'), 'unsafe asset path')
  return url
}

export async function sameOriginGet(url) {
  const signal = AbortSignal.timeout(5000)
  for (let hop = 0; ; hop++) {
    const res = await fetch(url, { method: 'GET', redirect: 'manual', cache: 'no-store', signal })
    if (![301, 302, 303, 307, 308].includes(res.status)) return res
    await res.body?.cancel()
    assert.ok(hop < 4, 'too many asset redirects')
    url = safeURL(res.headers.get('location'), url)
  }
}

async function text(res) {
  const reader = res.body.getReader()
  try {
    const chunks = []
    let bytes = 0
    for (;;) {
      const { value, done } = await reader.read()
      if (done) return Buffer.concat(chunks).toString('utf8')
      bytes += value.length
      assert.ok(bytes <= 256 * 1024, 'asset discovery document exceeds 256 KiB')
      chunks.push(value)
    }
  } finally { await reader.cancel() }
}

function check(res, url, types) {
  assert.equal(res.status, 200, `GET ${url.pathname} returned ${res.status}`)
  assert.ok(types.includes(responseType(res)), `GET ${url.pathname} expected ${types.join(' or ')}, got ${responseType(res)}`)
}

function indexAssets(html) {
  const root = htmlTree({ type: 'root', children: [{ type: 'raw', value: html }] })
  const assets = []
  const nodes = [root]
  while (nodes.length) {
    const { tagName, properties = {}, children = [] } = nodes.pop()
    nodes.push(...children)
    assert.notEqual(tagName, 'base', 'unexpected HTML base element')
    if (tagName === 'script' && Object.hasOwn(properties, 'src')) assets.push([properties.src, javascript])
    if (tagName !== 'link') continue
    const rel = (properties.rel ?? []).map((token) => token.toLowerCase())
    const types = rel.includes('stylesheet') ? mime['.css'] : rel.includes('modulepreload') ? javascript :
      rel.includes('manifest') ? mime['.webmanifest'] : null
    if (types || rel.some((token) => ['icon', 'apple-touch-icon', 'apple-touch-icon-precomposed', 'mask-icon', 'preload'].includes(token))) {
      assets.push([properties.href, types])
    }
  }
  return assets
}

function precacheAssets(source) {
  const nodes = [parseAst(source)]
  let list
  while (nodes.length) {
    const node = nodes.pop()
    const callee = node.type === 'CallExpression' && node.callee
    const workbox = callee && (callee.name === 'precacheAndRoute' ||
      (callee.type === 'MemberExpression' && (callee.computed ? callee.property.value : callee.property.name) === 'precacheAndRoute'))
    const shell = node.type === 'VariableDeclarator' && node.id.name === 'SHELL'
    if (workbox || shell) {
      const array = workbox ? node.arguments[0] : node.init
      assert.ok(!list && array?.type === 'ArrayExpression' && array.elements.length, 'expected one non-empty literal precache list')
      list = array.elements.map((entry) => {
        const fields = entry?.properties ?? []
        const key = (field) => field.key?.name ?? field.key?.value
        const url = fields.find((field) => key(field) === 'url')
        const revision = fields.find((field) => key(field) === 'revision')
        if (entry?.type === 'Literal' && typeof entry.value === 'string') return entry.value
        assert.ok(workbox && fields.length === 2 && fields.every((field) => field.type === 'Property' && !field.computed && field.kind === 'init') &&
          url?.value.type === 'Literal' && typeof url.value.value === 'string' && revision?.value.type === 'Literal' &&
          (revision.value.value === null || typeof revision.value.value === 'string'), 'unsupported precache entry')
        return url.value.value
      })
    }
    for (const child of Object.values(node).flat()) if (child?.type) nodes.push(child)
  }
  assert.ok(list, 'no supported precache list in sw.js')
  return list
}

export async function verifyServedAssets(origin) {
  const indexURL = new URL('/index.html', origin)
  const index = await sameOriginGet(indexURL)
  check(index, indexURL, mime['.html'])
  const html = await text(index)
  const refs = indexAssets(html)
  assert.ok(refs.length, 'no assets referenced by index.html')
  const assets = new Map()
  const add = (ref, base, hint) => {
    const url = safeURL(ref, base)
    const types = hint ?? mime[extname(url.pathname)]
    assert.ok(types, `unknown asset content type: ${url.pathname}`)
    if (!assets.has(url.href)) assets.set(url.href, new Set(types))
    else {
      const shared = new Set(types.filter((type) => assets.get(url.href).has(type)))
      assert.ok(shared.size, `conflicting asset types: ${url.pathname}`)
      assets.set(url.href, shared)
    }
  }
  for (const [ref, types] of refs) add(ref, new URL(index.url), types)
  const swURL = new URL('/sw.js', origin)
  const sw = await sameOriginGet(swURL)
  if (sw.status === 404) await sw.body?.cancel()
  else {
    const source = await text(sw)
    // Caddy serves index.html for a missing non-/assets file.
    if (!(sw.status === 200 && responseType(sw) === 'text/html' && source === html && sw.url === swURL.href)) {
      check(sw, swURL, javascript)
      for (const ref of precacheAssets(source)) add(ref, new URL(sw.url))
    }
  }
  assert.ok(assets.size <= 2048, 'too many discovered assets')
  for (const [href, types] of assets) {
    const url = new URL(href)
    const res = await sameOriginGet(url)
    await res.body?.cancel()
    check(res, url, [...types])
  }
  return assets.size
}
