/**
 * CSP smoke check (114 §2.1.2): loads the BUILT renderer (out/renderer/index.html) from file:// in real
 * Electron, as production does, and fails when the page's CSP differs from EXPECTED_CSP or when any
 * Content Security Policy violation is reported while it loads.
 *
 *   npm run build && npx electron scripts/cspSmoke.mjs
 *
 * No preload runs, so the app shows its offline layout; that is enough to catch a blocked stylesheet, script,
 * font or worker. 114.a.4 PR 2 changes EXPECTED_CSP to the S1b outcome recorded in RESEARCH.md.
 */
import { app, BrowserWindow } from 'electron'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'

const EXPECTED_CSP = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:"
const PAGE = join(import.meta.dirname, '..', 'out', 'renderer', 'index.html')
const SETTLE_MS = 3_000

const pageCsp = readFileSync(PAGE, 'utf8').match(/http-equiv="Content-Security-Policy" content="([^"]*)"/)?.[1] ?? null
const failures = pageCsp === EXPECTED_CSP ? [] : [`page CSP is ${JSON.stringify(pageCsp)}, expected ${JSON.stringify(EXPECTED_CSP)}`]

app.whenReady().then(async () => {
  const window = new BrowserWindow({ show: false, webPreferences: { sandbox: true, contextIsolation: true } })
  window.webContents.on('console-message', (event) => {
    if ((event.message ?? '').includes('Content Security Policy')) failures.push(event.message)
  })
  await window.loadURL(pathToFileURL(PAGE).href)
  setTimeout(() => {
    for (const failure of failures) console.error(`cspSmoke: ${failure}`)
    console.log(failures.length === 0 ? 'cspSmoke: ok, no CSP violation' : `cspSmoke: ${failures.length} failure(s)`)
    app.exit(failures.length === 0 ? 0 : 1)
  }, SETTLE_MS)
})
