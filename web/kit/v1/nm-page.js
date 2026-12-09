// nm-page.js: shared page behavior, served at /_kit/v1/nm-page.js. Load it with `defer`.
// 1. `button[data-time]` seeks the nearest preceding <video> and marks the current chapter.
// 2. `nav.toc a[href^="#"]` marks the section in view. It does nothing on a page without these.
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
    .map((link) => [link, document.getElementById(decodeURIComponent(link.hash.slice(1)))])
    .filter(([, section]) => section)
  if (!links.length) return
  let queued = false
  const update = () => {
    queued = false
    const line = innerHeight * 0.3
    mark(links.map(([link]) => link), links.findLast(([, section]) => section.getBoundingClientRect().top <= line)?.[0])
  }
  addEventListener('scroll', () => {
    if (queued) return
    queued = true
    requestAnimationFrame(update)
  }, { passive: true })
  addEventListener('resize', update)
  update()
})()
