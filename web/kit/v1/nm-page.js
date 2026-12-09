// nm-page.js: shared page behavior, served at /_kit/v1/nm-page.js. Load it with `defer`.
// 1. `button[data-time]` seeks the nearest preceding <video> and marks the current chapter.
// 2. `nav.toc a[href^="#"]` marks the section in view (the first one before any section), the last one at the page end, and a clicked one until the page moves away from it. It does nothing on a page without these.
// 3. nm-bridge, only when the neenmachine reader opened the page with `#nm1.<nonce>[.<restore>]`: it removes that
//    fragment, restores the stored video times (`video[id]`, no autoplay) and section, then reports each `video[id]` time
//    and the TOC section to the reader. Ids are `[A-Za-z0-9_-]{1,64}`. Without the fragment it sends nothing.
;(() => {
  const ID = /^[A-Za-z0-9_-]{1,64}$/
  const [, nonce, restore] = /^#nm1\.([A-Za-z0-9_-]{22})(?:\.([A-Za-z0-9_-]+))?$/.exec(location.hash) ?? []
  let send = () => {}
  let saved = null
  if (nonce && parent !== window) {
    try { history.replaceState(history.state, '', location.pathname + location.search) } catch {}
    send = (message) => parent.postMessage({ nm: 1, n: nonce, ...message }, '*')
    try { saved = JSON.parse(atob(restore.replaceAll('-', '+').replaceAll('_', '/'))) } catch {}
  }
  const time = (t) => typeof t === 'number' && t >= 0 && t <= 86400
  for (const [id, t] of Object.entries(saved?.media ?? {})) {
    const video = ID.test(id) && time(t) && document.getElementById(id)
    if (!(video instanceof HTMLVideoElement)) continue
    if (video.readyState) video.currentTime = t
    else video.addEventListener('loadedmetadata', () => { video.currentTime = t }, { once: true })
  }
  // After load: the browser settles its own scroll (the opening fragment) as loading completes.
  const scrollTo = () => document.getElementById(saved.section)?.scrollIntoView({ behavior: 'instant' })
  if (typeof saved?.section === 'string' && ID.test(saved.section)) {
    if (document.readyState === 'complete') scrollTo()
    else addEventListener('load', scrollTo, { once: true })
  }
  for (const video of document.querySelectorAll('video[id]')) {
    if (!ID.test(video.id)) continue
    let last = 0
    let seek = 0
    const report = () => {
      last = performance.now()
      send({ type: 'media', id: video.id, t: Math.min(Math.max(video.currentTime, 0), 86400) })
    }
    video.addEventListener('timeupdate', () => { if (performance.now() - last >= 5000) report() })
    // A scrubber drag seeks many times: report where it settles.
    video.addEventListener('seeked', () => { clearTimeout(seek); seek = setTimeout(report, 500) })
    video.addEventListener('pause', report)
    video.addEventListener('ended', report)
  }
  let reported = saved?.section ?? null
  const reportSection = (id) => {
    if (id === reported || !ID.test(id)) return
    reported = id
    send({ type: 'section', id })
  }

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
  let settle = 0
  // A clicked link stays marked while the page rests on its section: near the page end that section may never reach the line.
  let clicked = null
  let current = links[0]
  const atEnd = () => scrollY > 0 && scrollY + innerHeight >= document.documentElement.scrollHeight - 2
  const update = () => {
    queued = false
    const line = innerHeight * 0.3
    current = clicked ?? (atEnd() ? links.at(-1) : (links.findLast(([, section]) => section.getBoundingClientRect().top <= line) ?? links[0]))
    mark(links.map(([link]) => link), current?.[0])
  }
  // Once a scroll settles away from the clicked section (Back, a scrollbar drag, a script), drop the lock.
  const release = () => {
    const top = clicked?.[1].getBoundingClientRect().top
    if (clicked && !((top > -2 && top <= innerHeight * 0.3) || (atEnd() && top < innerHeight))) clicked = null
    update()
    reportSection(current[1].id)
  }
  for (const entry of links) entry[0].addEventListener('click', () => { clicked = entry; update(); reportSection(entry[1].id) })
  for (const type of ['wheel', 'touchstart', 'keydown']) addEventListener(type, () => { clicked = null }, { passive: true })
  addEventListener('scroll', () => {
    clearTimeout(settle)
    settle = setTimeout(release, 150)
    if (queued) return
    queued = true
    requestAnimationFrame(update)
  }, { passive: true })
  addEventListener('resize', update)
  update()
})()
