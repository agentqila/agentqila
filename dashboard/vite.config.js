import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import { readFileSync } from 'node:fs'

const pkg = JSON.parse(readFileSync(new URL('./package.json', import.meta.url), 'utf-8'))

export default defineConfig({
  plugins: [react()],
  // The bundle knows its own version (src/versionInfo.js); the footer compares it with GET /api/version.
  define: { __CC_VERSION__: JSON.stringify(pkg.version) },
  build: {
    outDir: '../python/context_compiler/dashboard/static',
    emptyOutDir: true,
    rollupOptions: {
      output: {
        // React and the router sit in their own long-lived chunks: an app release changes the page chunks, not these, so a
        // returning browser keeps them. (Other libraries are left to the bundler: forcing the chart or grid library into a
        // chunk of its own made two chunks import each other, and one ran before the other had initialised.)
        manualChunks(id) {
          if (!id.includes('node_modules')) return undefined
          if (/node_modules[\/](react-router|react-router-dom|@remix-run|cookie|set-cookie-parser)[\/]/.test(id)) return 'vendor-router'
          if (/node_modules[\/](react|react-dom|scheduler)[\/]/.test(id)) return 'vendor-react'
          return undefined
        },
      },
    },
  },
  server: {
    proxy: {
      // ws: the breakpoint socket goes through the same proxy (same origin, so the session cookie is sent)
      // CC_DEV_API points the dev server at another dashboard (a scratch stack) without editing this file
      '/api': { target: process.env.CC_DEV_API || 'http://localhost:8741', ws: true },
    }
  }
})
