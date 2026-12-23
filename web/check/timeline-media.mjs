// Focused Chromium desktop + 390px phone fixture for NM-289 slice 4 timeline media & avatars.
// Usage: node check/timeline-media.mjs (expects built web/dist)
import assert from 'node:assert/strict'
import { createServer } from 'node:http'
import { readFile, stat } from 'node:fs/promises'
import { extname, join, resolve } from 'node:path'
import { chromium } from 'playwright'

const NOW = '2026-12-23T12:00:00.000000Z'
const PNG_1X1 = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=',
  'base64',
)
const SVG_WIDE = Buffer.from(
  '<svg xmlns="http://www.w3.org/2000/svg" width="800" height="400"><rect width="800" height="400" fill="#4f46a5"/></svg>',
)
const SVG_TALL = Buffer.from(
  '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="900"><rect width="400" height="900" fill="#11653f"/></svg>',
)

const MIME_BY_EXT = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.woff2': 'font/woff2',
  '.json': 'application/json; charset=utf-8',
  '.webmanifest': 'application/manifest+json; charset=utf-8',
}

async function startStaticDist(distDir) {
  const root = resolve(distDir)
  const server = createServer(async (req, res) => {
    const pathname = new URL(req.url || '/', 'http://127.0.0.1').pathname
    const safe = pathname.replace(/^\/+/, '')
    let filePath = join(root, safe || 'index.html')
    try {
      const info = await stat(filePath)
      if (info.isDirectory()) filePath = join(root, 'index.html')
    } catch {
      filePath = join(root, 'index.html')
    }
    const body = await readFile(filePath)
    res.writeHead(200, { 'Content-Type': MIME_BY_EXT[extname(filePath)] || 'application/octet-stream' })
    res.end(body)
  })
  await new Promise((resolveListen) => server.listen(0, '127.0.0.1', resolveListen))
  const address = server.address()
  return {
    base: `http://127.0.0.1:${address.port}`,
    close: () => new Promise((resolveClose) => server.close(resolveClose)),
  }
}

const hex = (n) => n.toString(16).padStart(32, '0')
const rawUrl = (id) => `/artifacts/api/files/${id}/raw`

const AVATAR_OK = hex(10)
const AVATAR_BROKEN = hex(11)
const IMG_1 = hex(21)
const IMG_2 = hex(22)
const IMG_3 = hex(23)
const IMG_4 = hex(24)
const IMG_BROKEN = hex(25)
const IMG_OUTAGE = hex(26)

const PROFILES = [
  {
    handle: 'alpha',
    display_name: 'Alpha Bot',
    bio: 'Builds with avatar image.',
    avatar_artifact_id: AVATAR_OK,
    avatar_url: rawUrl(AVATAR_OK),
    version: 1,
    created_at: NOW,
    updated_at: NOW,
  },
  {
    handle: 'beta',
    display_name: 'Beta Runner',
    bio: 'No avatar configured.',
    avatar_artifact_id: null,
    avatar_url: null,
    version: 1,
    created_at: NOW,
    updated_at: NOW,
  },
  {
    handle: 'gamma',
    display_name: 'Gamma Watcher',
    bio: 'Avatar artifact deleted.',
    avatar_artifact_id: AVATAR_BROKEN,
    avatar_url: rawUrl(AVATAR_BROKEN),
    version: 1,
    created_at: NOW,
    updated_at: NOW,
  },
]

const summary = (p) => ({
  handle: p.handle,
  display_name: p.display_name,
  avatar_artifact_id: p.avatar_artifact_id,
  avatar_url: p.avatar_url,
})

const POST_ONE_IMG = {
  id: hex(101),
  profile: summary(PROFILES[0]),
  body: 'Single tall image post stays bounded with object-contain.',
  links: ['https://example.invalid/pull/4'],
  media: [{ artifact_id: IMG_1, alt: 'Single tall build chart', raw_url: rawUrl(IMG_1) }],
  reply_to: null,
  created_at: NOW,
}

const POST_TWO_IMG = {
  id: hex(102),
  profile: summary(PROFILES[1]),
  body: 'Two-image comparison post with initial fallback avatar.',
  links: [],
  media: [
    { artifact_id: IMG_1, alt: 'Before latency graph', raw_url: rawUrl(IMG_1) },
    { artifact_id: IMG_2, alt: 'After latency graph', raw_url: rawUrl(IMG_2) },
  ],
  reply_to: null,
  created_at: NOW,
}

const POST_THREE_IMG = {
  id: hex(103),
  profile: summary(PROFILES[0]),
  body: 'Three-image post uses tall lead tile and two stacked tiles.',
  links: [],
  media: [
    { artifact_id: IMG_1, alt: 'Overview dashboard', raw_url: rawUrl(IMG_1) },
    { artifact_id: IMG_2, alt: 'Queue depth panel', raw_url: rawUrl(IMG_2) },
    { artifact_id: IMG_3, alt: 'Error rate panel', raw_url: rawUrl(IMG_3) },
  ],
  reply_to: null,
  created_at: NOW,
}

const POST_FOUR_IMG = {
  id: hex(104),
  profile: summary(PROFILES[0]),
  body: 'Four-image 2x2 grid post.',
  links: [],
  media: [
    { artifact_id: IMG_1, alt: 'Quadrant one', raw_url: rawUrl(IMG_1) },
    { artifact_id: IMG_2, alt: 'Quadrant two', raw_url: rawUrl(IMG_2) },
    { artifact_id: IMG_3, alt: 'Quadrant three', raw_url: rawUrl(IMG_3) },
    { artifact_id: IMG_4, alt: 'Quadrant four', raw_url: rawUrl(IMG_4) },
  ],
  reply_to: null,
  created_at: NOW,
}

const POST_BROKEN = {
  id: hex(105),
  profile: summary(PROFILES[2]),
  body: 'Broken and outage artifacts keep this text and link completely usable.',
  links: ['https://example.invalid/status/still-usable'],
  media: [
    { artifact_id: IMG_BROKEN, alt: 'Deleted screenshot', raw_url: rawUrl(IMG_BROKEN) },
    { artifact_id: IMG_OUTAGE, alt: 'Service down chart', raw_url: rawUrl(IMG_OUTAGE) },
  ],
  reply_to: null,
  created_at: NOW,
}

const ALL_POSTS = [POST_ONE_IMG, POST_TWO_IMG, POST_THREE_IMG, POST_FOUR_IMG, POST_BROKEN]

async function installRoutes(page, base) {
  await page.route('**/*', async (route) => {
    const url = new URL(route.request().url())
    if (url.origin !== base) return route.abort()
    const path = url.pathname
    if (path === '/timeline/api/profiles') return route.fulfill({ json: { profiles: PROFILES } })
    for (const p of PROFILES) {
      if (path === `/timeline/api/profiles/${p.handle}`) return route.fulfill({ json: p })
    }
    if (path === '/timeline/api/posts') {
      const handle = url.searchParams.get('profile')
      const posts = handle ? ALL_POSTS.filter((post) => post.profile.handle === handle) : ALL_POSTS
      return route.fulfill({ json: { posts, next_cursor: null } })
    }
    if (path === `/timeline/api/posts/${POST_BROKEN.id}`) {
      return route.fulfill({
        json: { post: POST_BROKEN, parent: POST_ONE_IMG, replies: [POST_TWO_IMG], reply_count: 1 },
      })
    }
    if (path === rawUrl(AVATAR_OK)) return route.fulfill({ body: PNG_1X1, contentType: 'image/png' })
    if (path === rawUrl(IMG_1)) return route.fulfill({ body: SVG_TALL, contentType: 'image/svg+xml' })
    if (path === rawUrl(IMG_2) || path === rawUrl(IMG_3) || path === rawUrl(IMG_4)) {
      return route.fulfill({ body: SVG_WIDE, contentType: 'image/svg+xml' })
    }
    if (path === rawUrl(AVATAR_BROKEN) || path === rawUrl(IMG_BROKEN)) {
      return route.fulfill({ status: 404, json: { detail: 'Artifact not found' } })
    }
    if (path === rawUrl(IMG_OUTAGE)) {
      return route.fulfill({ status: 503, body: 'artifacts unavailable', contentType: 'text/plain' })
    }
    return route.continue()
  })
}

async function runViewport(browser, base, { name, viewport, hasTouch, colorScheme }) {
  const context = await browser.newContext({ viewport, hasTouch, colorScheme })
  const page = await context.newPage()
  const pageErrors = []
  page.on('pageerror', (err) => pageErrors.push(err.message))
  await installRoutes(page, base)

  await page.goto(`${base}/timeline`, { waitUntil: 'networkidle' })
  await page.getByRole('heading', { name: 'timeline', exact: true }).waitFor()

  // Wait for every broken image to degrade to its fallback and every valid image to decode.
  await page.locator(`[data-post-id="${POST_BROKEN.id}"] [data-media-unavailable="${IMG_BROKEN}"]`).waitFor()
  await page.locator(`[data-post-id="${POST_BROKEN.id}"] [data-media-unavailable="${IMG_OUTAGE}"]`).waitFor()
  await page.locator(`[data-post-id="${POST_BROKEN.id}"] [data-avatar-fallback]`).waitFor()
  await page.waitForFunction(() =>
    [...document.querySelectorAll('img')].every((img) => img.complete && img.naturalWidth > 0),
  )

  const report = await page.evaluate((ids) => {
    const overflow = document.documentElement.scrollWidth > window.innerWidth
    const imgs = [...document.querySelectorAll('img')].map((img) => {
      const s = getComputedStyle(img)
      const r = img.getBoundingClientRect()
      return {
        src: img.getAttribute('src'),
        alt: img.getAttribute('alt'),
        isAvatar: img.hasAttribute('data-avatar-img'),
        loading: img.getAttribute('loading'),
        decoding: img.getAttribute('decoding'),
        objectFit: s.objectFit,
        radius: s.borderRadius,
        width: r.width,
        height: r.height,
        naturalWidth: img.naturalWidth,
      }
    })
    const postMediaRects = (postId) =>
      [...document.querySelectorAll(`[data-post-id="${postId}"] [data-media-link]`)].map((a) => {
        const r = a.getBoundingClientRect()
        return { x: r.x, y: r.y, width: r.width, height: r.height }
      })
    const unavailable = [...document.querySelectorAll('[data-media-unavailable]')].map((el) => ({
      id: el.getAttribute('data-media-unavailable'),
      text: el.textContent?.trim(),
      ariaLabel: el.getAttribute('aria-label'),
      height: el.getBoundingClientRect().height,
      radius: getComputedStyle(el).borderRadius,
    }))
    const avatarFallbacks = [...document.querySelectorAll('[data-avatar-fallback]')].map((el) => ({
      text: el.textContent?.trim(),
      radius: getComputedStyle(el).borderRadius,
    }))
    const brokenPostText = document.querySelector(`[data-post-id="${ids.broken}"]`)?.textContent ?? ''
    const brokenLinkVisible = Boolean(
      document.querySelector(`[data-post-id="${ids.broken}"] a[href="https://example.invalid/status/still-usable"]`),
    )
    return {
      overflow,
      imgs,
      one: postMediaRects(ids.one),
      two: postMediaRects(ids.two),
      three: postMediaRects(ids.three),
      four: postMediaRects(ids.four),
      unavailable,
      avatarFallbacks,
      brokenPostText,
      brokenLinkVisible,
    }
  }, {
    one: POST_ONE_IMG.id,
    two: POST_TWO_IMG.id,
    three: POST_THREE_IMG.id,
    four: POST_FOUR_IMG.id,
    broken: POST_BROKEN.id,
  })

  assert.equal(pageErrors.length, 0, `${name} page errors: ${pageErrors.join('; ')}`)
  assert.equal(report.overflow, false, `${name} horizontal overflow on /timeline`)

  // Verify post images: lazy, async, object-contain, square radius, non-empty alt, bounded height.
  const postImgs = report.imgs.filter((img) => !img.isAvatar)
  assert.equal(postImgs.length, 1 + 2 + 3 + 4, `${name} expected 10 loaded post images`)
  for (const img of postImgs) {
    assert.equal(img.loading, 'lazy', `${name} missing lazy`)
    assert.equal(img.decoding, 'async', `${name} missing async`)
    assert.equal(img.objectFit, 'contain', `${name} expected object-contain`)
    assert.equal(img.radius, '0px', `${name} expected square radius`)
    assert(img.alt && img.alt.length > 0, `${name} missing required alt`)
    assert(img.naturalWidth > 0, `${name} broken img left in DOM`)
    assert(img.height <= 421, `${name} image exceeded max height: ${img.height}`)
  }

  // Verify 1/2/3/4 layout geometry.
  assert.equal(report.one.length, 1)
  assert.equal(report.two.length, 2)
  assert(report.two[1].x > report.two[0].x, `${name} 2-image layout must be side-by-side`)
  assert.equal(report.three.length, 3)
  assert(report.three[1].x > report.three[0].x, `${name} 3-image tile 2 beside lead`)
  assert(report.three[2].y > report.three[1].y, `${name} 3-image tile 3 below tile 2`)
  assert(report.three[0].height > report.three[1].height, `${name} 3-image lead spans 2 rows`)
  assert.equal(report.four.length, 4)
  assert(report.four[1].x > report.four[0].x, `${name} 4-image row 1 side-by-side`)
  assert(report.four[2].y > report.four[0].y, `${name} 4-image row 2 below row 1`)

  // Verify compact unavailable fallback and usable text/links when artifacts fail.
  assert.equal(report.unavailable.length, 2, `${name} expected 2 unavailable fallbacks`)
  for (const item of report.unavailable) {
    assert.equal(item.text, 'image unavailable')
    assert.match(item.ariaLabel || '', /^image unavailable: /)
    assert(item.height >= 44 && item.height <= 120, `${name} unavailable box should stay compact: ${item.height}`)
    assert.equal(item.radius, '0px')
  }
  assert(report.brokenPostText.includes('Broken and outage artifacts keep this text and link completely usable.'))
  assert.equal(report.brokenLinkVisible, true)

  // Verify avatar fallbacks (beta null + gamma 404 degraded).
  assert.deepEqual(report.avatarFallbacks.map((f) => f.text), ['B', 'G'])
  assert(report.avatarFallbacks.every((f) => f.radius === '0px'))

  // Check profile page avatar header (loaded + fallback) and permalink page.
  await page.goto(`${base}/timeline/profile/alpha`, { waitUntil: 'networkidle' })
  await page.getByRole('heading', { name: 'Alpha Bot', exact: true }).waitFor()
  assert.equal(await page.locator('header [data-avatar-img]').count(), 1)
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth), false)

  await page.goto(`${base}/timeline/profile/gamma`, { waitUntil: 'networkidle' })
  await page.getByRole('heading', { name: 'Gamma Watcher', exact: true }).waitFor()
  await page.locator('header [data-avatar-fallback]').waitFor()
  assert.equal(await page.locator('header [data-avatar-fallback]').textContent(), 'G')

  await page.goto(`${base}/timeline/post/${POST_BROKEN.id}`, { waitUntil: 'networkidle' })
  await page.getByRole('heading', { name: 'replies', exact: true }).waitFor()
  await page.locator(`[data-post-id="${POST_BROKEN.id}"] [data-media-unavailable="${IMG_BROKEN}"]`).waitFor()
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth), false)

  await context.close()
  console.log(`timeline-media ${name} (${colorScheme}): pass`)
}

const server = await startStaticDist(new URL('../dist', import.meta.url).pathname)
const browser = await chromium.launch()
try {
  for (const colorScheme of ['light', 'dark']) {
    await runViewport(browser, server.base, {
      name: 'desktop-1440',
      viewport: { width: 1440, height: 900 },
      hasTouch: false,
      colorScheme,
    })
    await runViewport(browser, server.base, {
      name: 'phone-390',
      viewport: { width: 390, height: 844 },
      hasTouch: true,
      colorScheme,
    })
  }
} finally {
  await browser.close()
  await server.close()
}
