import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import { readdir, readFile, writeFile } from 'node:fs/promises'
import { join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { promisify } from 'node:util'
import zlib from 'node:zlib'
import { defineConfig, type Plugin } from 'vite'

// Caddy serves these sidecars (`file_server { precompressed }`) instead of compressing each request at its default level.
// zstd 19 is the highest level without --ultra; the ultra levels gain nothing here. A pledged size keeps the window at
// most the file size, inside the 8 MB window browsers decode.
const zstd = promisify(zlib.zstdCompress)
const brotli = promisify(zlib.brotliCompress)
const gzip = promisify(zlib.gzip)
const compressible = /\.(css|js|json|svg|ttf|wasm)$/
function precompress(): Plugin {
  let assets = ''
  return {
    name: 'precompress',
    apply: 'build',
    configResolved: (config) => { assets = resolve(config.root, config.build.outDir, config.build.assetsDir) },
    writeBundle: async () => {
      const names = (await readdir(assets)).filter((name) => compressible.test(name))
      await Promise.all(names.map(async (name) => {
        const path = join(assets, name)
        const data = await readFile(path)
        const { constants } = zlib
        await Promise.all([
          ['.zst', zstd(data, { params: { [constants.ZSTD_c_compressionLevel]: 19 }, pledgedSrcSize: data.length })],
          ['.br', brotli(data, { params: { [constants.BROTLI_PARAM_QUALITY]: constants.BROTLI_MAX_QUALITY, [constants.BROTLI_PARAM_SIZE_HINT]: data.length } })],
          ['.gz', gzip(data, { level: constants.Z_BEST_COMPRESSION })],
        ].map(async ([suffix, encoded]) => {
          const bytes = await encoded as Buffer
          if (bytes.length < data.length) await writeFile(path + suffix, bytes)
        }))
      }))
    },
  }
}

export default defineConfig({
  server: { fs: { allow: ['.', '../services/board/src/nm_svc_board/assets/fonts'] } },
  // Vite already optimizes CSS. Keep the legacy rules out of a second pass.
  plugins: [react(), tailwindcss({ optimize: false }), precompress()],
  build: {
    // The entry is a <script>, which Vite's preload check does not see: it would add a modulepreload for the
    // entry on every lazy import, and Safari warns that the preload went unused. A fixed name lets the list skip it.
    rolldownOptions: { output: { entryFileNames: 'assets/entry-[hash].js' } },
    modulePreload: { resolveDependencies: (_, deps) => deps.filter((dep) => !dep.startsWith('assets/entry-')) },
  },
  resolve: {
    alias: {
      // The markdown parser runs in a worker, which has no `document`: use the entity decoder without the DOM.
      'decode-named-character-reference': fileURLToPath(new URL('node_modules/decode-named-character-reference/index.js', import.meta.url)),
    },
  },
})
