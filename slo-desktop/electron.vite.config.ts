import { defineConfig } from 'electron-vite'

export default defineConfig({
  main: {},
  preload: {
    build: {
      // A sandboxed preload can only require('electron') and a few Node builtins, so zod must be
      // bundled into it rather than left as a runtime require (contract.ts is imported there).
      externalizeDeps: { exclude: ['zod'] },
      rollupOptions: {
        // Sandboxed preloads cannot load ES modules; emit CommonJS (113.a.2.1 §7.1).
        output: { format: 'cjs', entryFileNames: '[name].cjs' }
      }
    }
  },
  renderer: {
    plugins: [
      {
        // Dev server only. The production CSP (index.html) stays strict. The dev page also needs
        // ws://localhost:9911 for the HMR socket, and 'unsafe-inline' styles because Vite injects
        // CSS as <style> tags during `electron-vite dev`.
        name: 'slo-desktop-dev-csp',
        apply: 'serve',
        transformIndexHtml(html: string): string {
          return html.replace(
            /(<meta http-equiv="Content-Security-Policy" content=")([^"]*)(")/,
            (_match: string, open: string, policy: string, close: string): string =>
              `${open}${policy.replace("style-src 'self'", "style-src 'self' 'unsafe-inline'")}; connect-src ws://localhost:9911 ws://127.0.0.1:9911${close}`
          )
        }
      }
    ],
    server: {
      host: '127.0.0.1',
      port: 9911,
      strictPort: true
    }
  }
})
