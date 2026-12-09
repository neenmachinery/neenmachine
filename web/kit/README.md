# page kit

served by the pages Caddy site at `/_kit/` (`platform/src/nm_platform/render.py`). usage: AGENTS.md "publish pages".

- `v1/nm-page.css`, `v1/nm-page.js`: owned here. keep v1 changes additive; a breaking change goes to `v2/`.
- `v1/katex-0.19.1/`: copied from the npm tarball `katex@0.19.1` (sha256 `24da5a599eb2fcede2e270b99a6ff48bca816beecc95feeb84e8cccbd1bb34fd`), files: `LICENSE`, `dist/katex.min.js`, `dist/katex.min.css`, `dist/contrib/auto-render.min.js`, `dist/fonts/*.woff2`. woff and ttf are left out: the CSS lists woff2 first.

update KaTeX: `npm pack katex@<version>`, copy the same files into a new `v1/katex-<version>/` (never change a versioned directory in place: it is cached as immutable), point the docs at it. keep the old directory: published pages link it.
