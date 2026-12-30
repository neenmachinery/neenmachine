// nm-page.js: shared page behavior, served at /_kit/v2/nm-page.js. Load it with `defer`.
// 1. `button[data-time]` seeks the nearest preceding <video> and marks the current chapter.
// 2. `nav.toc a[href^="#"]` marks the section in view (the first one before any section), the last one at the page end, and a clicked one (or the one a Back or Forward step names) until the page moves away from it. It does nothing on a page without these.
// 3. nm-bridge, only when the neenmachine reader opened the page with `#nm1.<nonce>[.<restore>]`: it removes that
//    fragment, restores the stored video times (`video[id]`, 2 s earlier, no autoplay) and section, then reports each
//    `video[id]` time and the TOC section (null above the first one) to the reader. Ids are `[A-Za-z0-9_-]{1,64}`.
//    In the reader, in-page `#` links scroll without navigating. Without the fragment it does none of this.

// One function scope: the kit adds no global names, so a page may use any name for its own.
;(() => {
  const BRIDGE_ID = /^[A-Za-z0-9_-]{1,64}$/

  // Seek each stored `video[id]` 2 s before its stored time (no autoplay). Returns the restore seeks by video: a restore
  // seek is not the reader's own, so it is not reported (the stored time stays, and resumes never drift back).
  const restoreMedia = (media) => {
    const restoring = new Map()
    for (const [id, t] of Object.entries(media ?? {})) {
      const video = BRIDGE_ID.test(id) && typeof t === 'number' && t >= 0 && t <= 86400 && document.getElementById(id)
      if (!(video instanceof HTMLVideoElement)) continue
      // A fixed 2 s back, so the resume always replays the same short lead-in.
      const seek = () => { restoring.set(video, Math.max(t - 2, 0)); video.currentTime = restoring.get(video) }
      if (video.readyState) seek()
      else video.addEventListener('loadedmetadata', seek, { once: true })
    }
    return restoring
  }

  // Report each `video[id]` time: at most one message per video per second, and then the latest time, so play and pause
  // at key-repeat speed stay far under the reader's flood limit.
  const reportMedia = (send, restoring) => {
    for (const video of document.querySelectorAll('video[id]')) {
      if (!BRIDGE_ID.test(video.id)) continue
      let last = -Infinity
      let later = 0
      let seek = 0
      const report = () => {
        clearTimeout(later)
        const wait = last + 1000 - performance.now()
        if (wait > 0) { later = setTimeout(report, wait); return }
        last = performance.now()
        send({ type: 'media', id: video.id, t: Math.min(Math.max(video.currentTime, 0), 86400) })
      }
      video.addEventListener('timeupdate', () => { if (!video.paused) report() })
      // A scrubber drag seeks many times: report where it settles. A restore seek is matched by its time: an engine can
      // merge it with a seek the reader makes at once into one `seeked`.
      video.addEventListener('seeked', () => {
        clearTimeout(seek)
        const restored = restoring.get(video)
        restoring.delete(video)
        if (restored === undefined || Math.abs(video.currentTime - restored) > 0.05) seek = setTimeout(report, 500)
      })
      video.addEventListener('pause', report)
      video.addEventListener('ended', report)
    }
  }

  // The section lands as soon as the DOM is parsed (this deferred script). A slow image or poster can still move it
  // until `load`: then it lands once more, unless the reader has started to read (scrolled, touched, or pressed a key).
  const restoreSection = (id) => {
    const section = typeof id === 'string' && BRIDGE_ID.test(id) ? document.getElementById(id) : null
    if (!section) return null
    section.scrollIntoView({ behavior: 'instant' })
    if (document.readyState === 'complete') return section
    const inputs = ['wheel', 'touchstart', 'keydown', 'mousedown']
    const read = () => {
      removeEventListener('load', again)
      for (const type of inputs) removeEventListener(type, read, true)
    }
    const again = () => { read(); section.scrollIntoView({ behavior: 'instant' }) }
    addEventListener('load', again)
    for (const type of inputs) addEventListener(type, read, { capture: true, passive: true })
    return section
  }

  // What an in-page link points at, as the HTML spec finds it: the element (raw id, then decoded), 'top' for `#` and
  // `#top` without such an element, or null. A malformed escape stays the raw id.
  const linkTarget = (href) => {
    const raw = href.slice(1)
    let id = raw
    try { id = decodeURIComponent(raw) } catch {}
    return document.getElementById(raw) ?? document.getElementById(id) ?? (raw === '' || /^top$/i.test(id) ? 'top' : null)
  }

  // The fragment (with its `#`) of a link into this document, resolved as the browser does, so `#x` and `./#x` both
  // count; null for any other link. HTML `a` and `area`, SVG `a` with `href` or `xlink:href`.
  const inPageFragment = (link) => {
    const href = link.getAttribute('href') ?? link.getAttributeNS('http://www.w3.org/1999/xlink', 'href')
    if (!href?.includes('#')) return null
    let url
    try { url = new URL(href, document.baseURI).href } catch { return null }
    const at = url.indexOf('#')
    return url.slice(0, at) === location.href.split('#')[0] ? url.slice(at) : null
  }

  // WebKit fires the frame's `load` on every in-page `#` navigation and history step, and the reader stops the bridge
  // at a second load. So in the reader every in-page link scrolls without navigating: no URL or history change.
  const interceptLinks = () => addEventListener('click', (event) => {
    const link = event.target instanceof Element && event.target.closest('a[*|href], area[href]')
    if (!link || event.defaultPrevented || event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
    const fragment = inPageFragment(link)
    if (fragment === null) return
    event.preventDefault()
    const target = linkTarget(fragment)
    if (target === 'top') return scrollTo(0, 0)
    if (!target) return
    // Like native fragment navigation, open the closed `details` whose content holds the target: not a details that
    // is the target, nor one whose summary holds it.
    for (let d = target.parentElement?.closest('details:not([open])'); d; d = d.parentElement?.closest('details:not([open])')) {
      if (!d.querySelector(':scope > summary')?.contains(target)) d.open = true
    }
    target.scrollIntoView()
    // Like a native anchor, the next Tab goes on from the target: focus moves there, with a ring only for a keyboard
    // activation (detail 0). A pointer click asks for no ring: WebKit shows one for any script focus otherwise. A text
    // field gets the browser's own rule, which always shows its ring, as native.
    // A natively focusable target (input, button, link, video) keeps its Tab order: tabindex only when focus did not
    // land, and none left behind on a target that cannot take focus at all (disabled, hidden).
    const focus = target.matches('input, textarea, select') ? { preventScroll: true } : { preventScroll: true, focusVisible: event.detail === 0 }
    target.focus(focus)
    if (document.activeElement !== target && !target.hasAttribute('tabindex')) {
      target.setAttribute('tabindex', '-1')
      target.focus(focus)
      if (document.activeElement !== target) target.removeAttribute('tabindex')
    }
  })

  // The bridge: returns the restored section (or null) and the section reporter the TOC calls.
  const nmBridge = () => {
    const [, nonce, restore] = /^#nm1\.([A-Za-z0-9_-]{22})(?:\.([A-Za-z0-9_-]+))?$/.exec(location.hash) ?? []
    if (!nonce || parent === window) return { restored: null, reportSection() {} }
    try { history.replaceState(history.state, '', location.pathname + location.search) } catch {}
    const send = (message) => parent.postMessage({ nm: 1, n: nonce, ...message }, '*')
    let saved = null
    try { saved = JSON.parse(atob(restore.replaceAll('-', '+').replaceAll('_', '/'))) } catch {}
    reportMedia(send, restoreMedia(saved?.media))
    const section = restoreSection(saved?.section)
    interceptLinks()
    let reported = section ? section.id : null
    return {
      restored: section,
      reportSection(id) {
        if (id === reported || (id !== null && !BRIDGE_ID.test(id))) return
        reported = id
        send({ type: 'section', id })
      },
    }
  }

  const bridge = nmBridge()
  const videos = [...document.querySelectorAll('video')]
  const chapters = new Map()
  for (const button of document.querySelectorAll('button[data-time]')) {
    const video = videos.findLast((v) => v.compareDocumentPosition(button) & Node.DOCUMENT_POSITION_FOLLOWING)
    if (!video) continue
    if (!chapters.has(video)) chapters.set(video, [])
    chapters.get(video).push(button)
    button.addEventListener('click', () => {
      // Land just past the start: on a cue boundary Chromium keeps showing the previous caption. A chapter time at or
      // past the end lands just before it, so play() does not end at once or restart from 0.
      const end = Number.isFinite(video.duration) ? video.duration - 0.1 : Infinity
      video.currentTime = Math.max(Math.min(Number(button.dataset.time) + 0.01, end), 0)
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
  // The restored section holds the same lock, so a resume near the end keeps it.
  let clicked = links.find(([, section]) => section === bridge.restored) ?? null
  let current = links[0]
  // Above the first section (the title and lede): the TOC marks the first one, the bridge reports no section.
  let above = false
  const atEnd = () => scrollY > 0 && scrollY + innerHeight >= document.documentElement.scrollHeight - 2
  const update = () => {
    queued = false
    const line = innerHeight * 0.3
    const reached = links.findLast(([, section]) => section.getBoundingClientRect().top <= line)
    above = !clicked && !atEnd() && !reached
    current = clicked ?? (atEnd() ? links.at(-1) : (reached ?? links[0]))
    mark(links.map(([link]) => link), current?.[0])
  }
  // Once a scroll settles away from the clicked section (Back, a scrollbar drag, a script), drop the lock.
  const release = () => {
    const top = clicked?.[1].getBoundingClientRect().top
    if (clicked && !((top > -2 && top <= innerHeight * 0.3) || (atEnd() && top < innerHeight))) clicked = null
    update()
    bridge.reportSection(above ? null : current[1].id)
  }
  const later = () => {
    clearTimeout(settle)
    settle = setTimeout(release, 150)
  }
  for (const entry of links) entry[0].addEventListener('click', () => { clicked = entry; update(); bridge.reportSection(entry[1].id) })
  for (const type of ['wheel', 'touchstart', 'keydown']) addEventListener(type, () => { clicked = null }, { passive: true })
  // History back or forward between sections: mark the section the URL now names (it holds the lock like a click, so a
  // section near the page end stays marked), else follow where the page really is.
  for (const type of ['hashchange', 'popstate']) addEventListener(type, () => {
    const target = linkTarget(location.hash || '#')
    clicked = links.find(([, section]) => section === target) ?? null
    update()
    later()
  })
  addEventListener('scroll', () => {
    later()
    if (queued) return
    queued = true
    requestAnimationFrame(update)
  }, { passive: true })
  addEventListener('resize', update)
  update()
})()

// Optional blocks are independent of chapters, TOC, and the reader bridge above.
;(() => {
  const kitUrl = document.currentScript.src
  function load(relativeUrl) {
    return new Promise((resolve, reject) => {
      const script = document.createElement('script')
      script.src = new URL(relativeUrl, kitUrl).href
      script.onload = resolve
      script.onerror = reject
      document.head.append(script)
    })
  }

  for (const list of document.querySelectorAll('.tabs [role="tablist"]')) {
    const group = list.closest('.tabs')
    const entries = [...list.querySelectorAll('[role="tab"]')].flatMap(tab => {
      const panel = document.getElementById(tab.getAttribute('aria-controls'))
      return panel?.closest('.tabs') === group && panel.matches('[role="tabpanel"]')
        ? [{ tab, panel }] : []
    })
    function select(active) {
      for (const entry of entries) {
        const on = entry === active
        entry.tab.setAttribute('aria-selected', String(on))
        entry.tab.tabIndex = on ? 0 : -1
        entry.panel.hidden = !on
      }
    }
    for (const entry of entries) entry.tab.addEventListener('click', () => select(entry))
    list.addEventListener('keydown', event => {
      const i = entries.findIndex(({ tab }) => tab === event.target)
      if (i < 0 || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return
      const last = entries.length - 1
      let next
      switch (event.key) {
        case 'ArrowRight': next = i === last ? 0 : i + 1; break
        case 'ArrowLeft': next = i === 0 ? last : i - 1; break
        case 'Home': next = 0; break
        case 'End': next = last; break
        default: return
      }
      event.preventDefault()
      select(entries[next])
      entries[next].tab.focus()
    })
  }

  const code = document.querySelectorAll('pre code[class*="language-"]')
  const diagrams = [...document.querySelectorAll('pre.mermaid')].map(pre => ({ pre, svg: null, error: null }))
  function enhance() {
    if (code.length) {
      load('./highlight-11.11.1/highlight.min.js').then(() => {
        for (const el of code) window.hljs.highlightElement(el)
      }).catch(() => { /* Leave the original code readable. */ })
    }
    if (diagrams.length) {
      const failAll = message => { for (const block of diagrams) showDiagramError(block, message) }
      load('./mermaid-11.17.2/mermaid.min.js').then(async () => {
        await document.fonts.ready
        setupDiagrams(window.mermaid, failAll)
      }, () => failAll('could not load Mermaid'))
    }
  }
  // Do not delay the bridge's load-time resume by fetching an optional library.
  if (document.readyState === 'complete') enhance()
  else addEventListener('load', enhance, { once: true })

  // Shown in place of the drawing, with the source below it. The message is text, never HTML.
  function showDiagramError(block, message) {
    block.svg?.remove()
    block.svg = null
    if (!block.error) {
      block.error = document.createElement('p')
      block.error.className = 'diagram-error'
      block.error.setAttribute('role', 'note')
      block.pre.before(block.error)
    }
    block.error.textContent = `diagram failed: ${message}`
    block.pre.hidden = false
  }

  function setupDiagrams(mermaid, failAll) {
    const scheme = matchMedia('(prefers-color-scheme: dark)')
    let revision = 0
    let running = false
    async function render() {
      revision++
      if (running) return
      running = true
      try {
        let current
        do {
          current = revision
          mermaid.initialize({
            startOnLoad: false, securityLevel: 'strict', theme: 'base',
            themeVariables: diagramTheme(), htmlLabels: false, suppressErrorRendering: true,
            flowchart: { curve: 'linear' }, sequence: { mirrorActors: false },
          })
          for (const [i, block] of diagrams.entries()) {
            if (current !== revision) break
            try {
              const { svg } = await mermaid.render(`nm-diagram-${i}-${current}`, block.pre.textContent)
              if (current !== revision) break
              const host = document.createElement('template')
              host.innerHTML = svg
              const drawing = host.content.querySelector('svg')
              drawing.setAttribute('role', 'img')
              if (block.pre.hasAttribute('aria-label') || !drawing.hasAttribute('aria-labelledby')) {
                drawing.setAttribute('aria-label', block.pre.getAttribute('aria-label') || 'Diagram')
              }
              block.error?.remove()
              block.error = null
              if (block.svg) block.svg.replaceWith(drawing)
              else block.pre.after(drawing)
              block.svg = drawing
              block.pre.hidden = true
            } catch (error) {
              // A failed diagram says so, keeps its source readable, and does not stop later diagrams.
              if (current !== revision) break
              showDiagramError(block, error?.message || String(error))
            }
          }
        } while (current !== revision)
      } finally {
        running = false
      }
    }
    // A setup error (not one diagram's) fails every diagram visibly.
    const draw = () => render().catch(error => failAll(error?.message || String(error)))
    scheme.addEventListener('change', draw)
    draw()
  }

  function diagramTheme() {
    const style = getComputedStyle(document.body)
    const token = name => style.getPropertyValue(name).trim()
    const paper = token('--paper'), panel = token('--panel'), ink = token('--ink')
    const muted = token('--muted'), line = token('--line'), pill = token('--pill'), grid = token('--grid')
    return {
      darkMode: false, background: panel, fontFamily: token('--structure-font') || token('--sans'), fontSize: '13px',
      primaryColor: paper, primaryTextColor: ink, primaryBorderColor: muted,
      secondaryColor: pill, secondaryTextColor: ink, secondaryBorderColor: muted,
      tertiaryColor: grid, tertiaryTextColor: ink, tertiaryBorderColor: line,
      lineColor: muted, textColor: ink, mainBkg: paper, nodeBorder: muted, clusterBkg: panel, clusterBorder: line,
      edgeLabelBackground: panel, titleColor: ink,
      actorBkg: paper, actorBorder: muted, actorTextColor: ink, actorLineColor: line,
      signalColor: ink, signalTextColor: ink, labelBoxBkgColor: pill, labelBoxBorderColor: muted, labelTextColor: ink,
      noteBkgColor: pill, noteBorderColor: muted, noteTextColor: ink, sequenceNumberColor: paper,
      stateBkg: paper, stateBorder: muted, compositeBackground: panel, transitionColor: muted, transitionLabelColor: ink,
      specialStateColor: ink, innerEndBackground: ink,
    }
  }
})()
