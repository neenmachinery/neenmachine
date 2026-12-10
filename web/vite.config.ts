import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import { fileURLToPath } from 'node:url'
import { defineConfig } from 'vite'

export default defineConfig({
  server: { fs: { allow: ['.', '../services/board/src/nm_svc_board/assets/fonts'] } },
  // Vite already optimizes CSS. Keep the legacy rules out of a second pass.
  plugins: [react(), tailwindcss({ optimize: false })],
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
