// CSP smoke check (114 §2.1.2). Run after `npm run build`:  npx electron scripts/cspSmoke.mjs
//
// Loads the BUILT renderer from file:// under its production CSP and fails when the page's CSP differs from
// EXPECTED_CSP, on any CSP report, on any `style=` attribute on a code card, or on a fold that leaves blank rows.
// It also imports every lazy grammar chunk, and opens one TypeScript file in Monaco (the lazy `monacoSurface`
// chunk): the file must render with syntax colours in the dark and the light theme, and the TypeScript worker must
// start (it reports the file's syntax error as a marker). EXPECTED_CSP is the S1b outcome (RESEARCH.md, D17): Monaco writes inline
// style attributes, so `style-src` has 'unsafe-inline'. Exits 0 on pass, 1 on failure.
import { app, BrowserWindow } from 'electron'
import { readdirSync, readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const EXPECTED_CSP = "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; worker-src 'self'"
const rendererDir = join(dirname(fileURLToPath(import.meta.url)), '..', 'out', 'renderer')
const pageCsp = readFileSync(join(rendererDir, 'index.html'), 'utf8').match(/http-equiv="Content-Security-Policy" content="([^"]*)"/)?.[1] ?? null
const grammarChunks = readdirSync(join(rendererDir, 'assets')).filter((name) => /^(dockerfile|elixir)-.*\.js$/.test(name))
const monacoChunk = readdirSync(join(rendererDir, 'assets')).find((name) => /^monacoSurface-.*\.js$/.test(name))
const monacoCss = readdirSync(join(rendererDir, 'assets')).find((name) => /^monacoSurface-.*\.css$/.test(name))

// A TypeScript file with comments, strings, numbers, types, keywords, and one syntax error for the worker to mark.
const MONACO_SAMPLE = [
  'export interface User { readonly name: string }',
  '// greets a user',
  'export function greet(user: User): string {',
  "  return 'hi ' + user.name + 42",
  '}',
  'const broken = ;'
].join('\n')

// Runs in the page: opens the sample through MonacoSurface, as the editor does, in the dark theme and then the light.
const openInMonaco = `async function openInMonaco() {
  const until = async (isDone) => { for (let i = 0; i < 100 && !isDone(); i++) await new Promise((r) => setTimeout(r, 100)); return isDone() }
  // The app's own import goes through Vite's preload helper, which adds this stylesheet; a bare import does not.
  const stylesheet = Object.assign(document.createElement('link'), { rel: 'stylesheet', href: './assets/${monacoCss}' })
  document.head.append(stylesheet)
  await new Promise((resolve) => stylesheet.addEventListener('load', resolve, { once: true }))
  const chunk = await import('./assets/${monacoChunk}')
  const MonacoSurface = chunk.MonacoSurface ?? Object.values(chunk).find((value) => value?.MonacoSurface)?.MonacoSurface
  const host = document.createElement('div')
  host.style.setProperty('width', '640px'); host.style.setProperty('height', '320px')
  document.body.prepend(host)
  const changedIds = []
  const carets = []
  const surface = new MonacoSurface({ host, onContentChanged: (event) => changedIds.push(event.documentId), onCaretMoved: (caret) => carets.push(caret) })
  surface.openDocument({ documentId: 'local:/smoke:src/greet.ts', text: ${JSON.stringify(MONACO_SAMPLE)}, languageName: 'typescript', isReadOnly: true })
  surface.showDocument({ documentId: 'local:/smoke:src/greet.ts' })
  const colours = () => new Set([...host.querySelectorAll('.view-line span span')].map((span) => getComputedStyle(span).color)).size
  const background = () => getComputedStyle(host.querySelector('.monaco-editor-background')).backgroundColor
  await until(() => colours() >= 5)
  const dark = { colours: colours(), background: background() }
  document.documentElement.setAttribute('data-theme', 'light')
  await until(() => background() !== dark.background)
  const light = { colours: colours(), background: background() }
  // The chunk's exports are minified; Monaco's \`editor\` namespace is the one with getModelMarkers.
  const monacoEditor = Object.values(chunk).find((value) => typeof value?.getModelMarkers === 'function')
  const workerMarked = await until(() => monacoEditor.getModelMarkers({ owner: 'typescript' }).length > 0)
  const lines = host.querySelectorAll('.view-line').length
  // 114.b.E: the status bar's caret report: a reveal moves the caret; Monaco detects the sample's 2-space indentation.
  surface.revealLine({ documentId: 'local:/smoke:src/greet.ts', line: 4 })
  const caret = carets.at(-1) ?? null
  // 114.a.5: a reload replaces the text as one undoable edit, and an undo returns to the saved content version.
  const editId = 'local:/smoke:src/edit.ts'
  surface.openDocument({ documentId: editId, text: 'a\\nb\\nc', languageName: 'typescript', isReadOnly: false })
  surface.showDocument({ documentId: editId })
  const savedVersion = surface.contentVersion({ documentId: editId })
  surface.replaceText({ documentId: editId, text: 'new\\na\\nb\\nc', mapLine: (line) => line + 1 })
  const replacedText = surface.readText({ documentId: editId })
  monacoEditor.getModels().find((model) => model.uri.path.endsWith('src/edit.ts')).undo()
  const edit = {
    replacedText,
    undoneText: surface.readText({ documentId: editId }),
    isBackAtSavedVersion: surface.contentVersion({ documentId: editId }) === savedVersion,
    changeEvents: changedIds.filter((id) => id === editId).length
  }
  // 114.a.6: the diff editor opens once in the same host and marks the changed line, under the same CSP.
  surface.showDiff({
    original: { text: 'a\\nb\\nc', languageName: 'typescript', label: 'HEAD' },
    modified: { text: 'a\\nB\\nc', languageName: 'typescript', label: 'Working tree' },
    layout: 'side_by_side'
  })
  const diffMarked = await until(() => host.querySelector('.monaco-diff-editor .line-insert, .monaco-diff-editor .char-insert') !== null)
  surface.showDocument({ documentId: editId })
  return { lines, dark, light, workerMarked, edit, diffMarked, caret }
}`

// Runs in the page: 35 lines folded to 30, each line holding its own line break; then the Monaco check.
const pageCheck = `(async () => {
  ${openInMonaco}
  for (const chunk of ${JSON.stringify(grammarChunks)}) await import('./assets/' + chunk)
  const lines = Array.from({ length: 35 }, (_, i) => '<span class="code-line" data-n="' + (i + 1) + '">let v' + i + ' = ' + i + '\\n</span>').join('')
  const host = document.createElement('div')
  host.innerHTML = '<figure class="codecard codecard--snippet" data-line-numbers="on" data-wrap="off" data-collapsed="on"><pre><code class="code-lines">' + lines + '</code></pre></figure>'
  document.body.append(host)
  const code = host.querySelector('code')
  const lineHeight = code.firstElementChild.getBoundingClientRect().height
  const card = { grammarChunks: ${grammarChunks.length}, visibleRows: Math.round(code.getBoundingClientRect().height / lineHeight), styleAttributes: document.querySelectorAll('.codecard[style], .codecard [style]').length }
  return { ...card, monaco: await openInMonaco() }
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
    ...(result.visibleRows === 30 ? [] : [`folded card shows ${result.visibleRows} rows, expected 30`]),
    ...(result.monaco.lines >= 6 ? [] : [`Monaco shows ${result.monaco.lines} lines, expected 6`]),
    ...[result.monaco.dark, result.monaco.light].filter((theme) => theme.colours < 5).map((theme) => `Monaco shows ${theme.colours} token colours on ${theme.background}, expected at least 5`),
    ...(result.monaco.light.background === result.monaco.dark.background ? ['Monaco did not follow data-theme'] : []),
    ...(result.monaco.workerMarked ? [] : ['the TypeScript worker did not mark the syntax error']),
    ...(result.monaco.edit.replacedText === 'new\na\nb\nc' && result.monaco.edit.undoneText === 'a\nb\nc' ? [] : [`Monaco replaceText/undo gave ${JSON.stringify(result.monaco.edit)}`]),
    ...(result.monaco.edit.isBackAtSavedVersion ? [] : ['an undo did not return to the saved content version']),
    ...(result.monaco.edit.changeEvents >= 2 ? [] : ['Monaco did not report the replace and the undo as content changes']),
    ...(result.monaco.diffMarked ? [] : ['the Monaco diff editor did not mark the changed line']),
    ...(JSON.stringify(result.monaco.caret) === JSON.stringify({ documentId: 'local:/smoke:src/greet.ts', line: 4, column: 1, indentation: { usesTabs: false, size: 2 } })
      ? []
      : [`Monaco reported the caret as ${JSON.stringify(result.monaco.caret)}, expected line 4, column 1, spaces of 2`])
  ]
  console.log(JSON.stringify({ ...result, cspReports: cspReports.length, failures }, null, 2))
  app.exit(failures.length === 0 ? 0 : 1)
})
