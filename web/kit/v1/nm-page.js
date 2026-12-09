// nm-page.js: shared page behavior, served at /_kit/v1/nm-page.js. Load it with `defer`.
// 1. `button[data-time]` seeks the nearest preceding <video> and marks the current chapter.
// 2. `nav.toc a[href^="#"]` marks the section in view, the last one at the page end, and a clicked one at once. It does nothing on a page without these.
;(() => {
  const videos = [...document.querySelectorAll('video')]
  const chapters = new Map()
  for (const button of document.querySelectorAll('button[data-time]')) {
    const video = videos.findLast((v) => v.compareDocumentPosition(button) & Node.DOCUMENT_POSITION_FOLLOWING)
    if (!video) continue
    if (!chapters.has(video)) chapters.set(video, [])
    chapters.get(video).push(button)
    button.addEventListener('click', () => {
      // Land just past the start: on a cue boundary Chromium keeps showing the previous caption.
      video.currentTime = Number(button.dataset.time) + 0.01
      video.play()
    })
  }
  const mark = (items, current) => {
    for (const item of items) {
      if (item === current) item.setAttribute('aria-current', 'true')
      else item.removeAttribute('aria-current')
    }
  }
  for (const [video, buttons] of chapters) {
    const update = () => mark(buttons, buttons.findLast((b) => Number(b.dataset.time) <= video.currentTime))
    video.addEventListener('timeupdate', update)
    video.addEventListener('seeked', update)
    update()
  }

  const links = [...document.querySelectorAll('nav.toc a[href^="#"]')]
    .map((link) => [link, document.getElementById(link.getAttribute('href').slice(1))])
    .filter(([, section]) => section)
  if (!links.length) return
  let queued = false
  // A clicked link stays marked until the reader scrolls: its section may never reach the line near the page end.
  let clicked = null
  const update = () => {
    queued = false
    const line = innerHeight * 0.3
    const end = scrollY > 0 && scrollY + innerHeight >= document.documentElement.scrollHeight - 2
    const current = clicked ?? (end ? links.at(-1) : links.findLast(([, section]) => section.getBoundingClientRect().top <= line))
    mark(links.map(([link]) => link), current?.[0])
  }
  for (const entry of links) entry[0].addEventListener('click', () => { clicked = entry; update() })
  for (const type of ['wheel', 'touchstart', 'keydown']) addEventListener(type, () => { clicked = null }, { passive: true })
  addEventListener('scroll', () => {
    if (queued) return
    queued = true
    requestAnimationFrame(update)
  }, { passive: true })
  addEventListener('resize', update)
  update()
})()
