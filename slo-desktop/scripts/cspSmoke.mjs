// CSP smoke check (114 §2.1.2). Run after `npm run build`:  npx electron scripts/cspSmoke.mjs
//
// Loads the BUILT renderer from file:// under its production CSP and fails when the page's CSP differs from
// EXPECTED_CSP, on any CSP report, on any `style=` attribute on a code card, or on a fold that leaves blank rows.
// It also imports every lazy grammar chunk. (The app sets some styles through CSSOM, which the CSP allows.)
// 114.a.4 PR 2 changes EXPECTED_CSP to the S1b outcome recorded in RESEARCH.md. Exits 0 on pass, 1 on failure.
import { app, BrowserWindow } from 'electron'
import { readdirSync, readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const EXPECTED_CSP = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:"
const rendererDir = join(dirname(fileURLToPath(import.meta.url)), '..', 'out', 'renderer')
const pageCsp = readFileSync(join(rendererDir, 'index.html'), 'utf8').match(/http-equiv="Content-Security-Policy" content="([^"]*)"/)?.[1] ?? null
const grammarChunks = readdirSync(join(rendererDir, 'assets')).filter((name) => /^(dockerfile|elixir)-.*\.js$/.test(name))

// Runs in the page: 35 lines folded to 30, each line holding its own line break.
const pageCheck = `(async () => {
  for (const chunk of ${JSON.stringify(grammarChunks)}) await import('./assets/' + chunk)
  const lines = Array.from({ length: 35 }, (_, i) => '<span class="code-line" data-n="' + (i + 1) + '">let v' + i + ' = ' + i + '\\n</span>').join('')
  const host = document.createElement('div')
  host.innerHTML = '<figure class="codecard codecard--snippet" data-line-numbers="on" data-wrap="off" data-collapsed="on"><pre><code class="code-lines">' + lines + '</code></pre></figure>'
  document.body.append(host)
  const code = host.querySelector('code')
  const lineHeight = code.firstElementChild.getBoundingClientRect().height
  return { grammarChunks: ${grammarChunks.length}, visibleRows: Math.round(code.getBoundingClientRect().height / lineHeight), styleAttributes: document.querySelectorAll('.codecard[style], .codecard [style]').length }
})()`

app.whenReady().then(async () => {
  const window = new BrowserWindow({ show: false, webPreferences: { sandbox: true, contextIsolation: true } })
  const cspReports = []
  window.webContents.on('console-message', (event) => {
    if ((event.message ?? '').includes('Content Security Policy')) cspReports.push(event.message)
  })
  await window.loadFile(join(rendererDir, 'index.html'))
  const result = await window.webContents.executeJavaScript(pageCheck)
  const failures = [
    ...(pageCsp === EXPECTED_CSP ? [] : [`page CSP is ${JSON.stringify(pageCsp)}, expected ${JSON.stringify(EXPECTED_CSP)}`]),
    ...cspReports.map((message) => `CSP: ${message}`),
    ...(result.grammarChunks === 0 ? ['no lazy grammar chunk found in the build'] : []),
    ...(result.styleAttributes > 0 ? [`${result.styleAttributes} element(s) with a style attribute`] : []),
    ...(result.visibleRows === 30 ? [] : [`folded card shows ${result.visibleRows} rows, expected 30`])
  ]
  console.log(JSON.stringify({ ...result, cspReports: cspReports.length, failures }, null, 2))
  app.exit(failures.length === 0 ? 0 : 1)
})
