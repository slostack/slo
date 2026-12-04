import * as monaco from 'monaco-editor'
import { colorSchemeOf, monacoThemeOf, readCodePalette, type ColorScheme } from './monacoTheme'
import { installMonacoWorkers } from './monacoWorkers'

/** One open file: its Monaco model, where the user left it, and the mark of the last revealed line. */
interface SurfaceDocument {
  readonly model: monaco.editor.ITextModel
  readonly isReadOnly: boolean
  /** Null until the user leaves the document for another one. */
  viewState: monaco.editor.ICodeEditorViewState | null
  /** The decoration marking the last revealed line; empty before the first reveal. */
  revealedLineDecorationIds: string[]
}

/** The Monaco theme names of the app's colour schemes. */
const THEME_NAME_BY_SCHEME: Readonly<Record<ColorScheme, string>> = { light: 'slo-light', dark: 'slo-dark' }

/**
 * The loaded Monaco editor behind `MonacoEngine` (114 §6.5.2). This module, and `monaco-editor` with it, is the lazy
 * chunk: `MonacoEngine.start` imports it the first time the editor opens, so Monaco never slows the chat start.
 *
 * WHAT: One editor view in `host`; one model per open document; the view swaps models and keeps each one's scroll
 * and cursor. It re-measures when `host` resizes and re-themes when the app's `data-theme` changes.
 * WHO: Only `MonacoEngine`, and `scripts/cspSmoke.mjs`, which imports this chunk to open a file in the built page.
 * WHEN: From the first open of the editor until the window closes.
 */
export class MonacoSurface {
  private readonly editor: monaco.editor.IStandaloneCodeEditor
  private readonly documents: Map<string, SurfaceDocument> = new Map()
  private shownId: string | null = null
  private readonly observers: ReadonlyArray<{ disconnect(): void }>

  /**
   * Creates the editor inside `host`.
   *
   * @param {{ host: HTMLElement }} options - The element Monaco fills; its size is the editor's size.
   */
  constructor({ host }: { readonly host: HTMLElement }) {
    installMonacoWorkers()
    // Imports cannot resolve inside a single file, so semantic diagnostics would mark every import as missing.
    for (const defaults of [monaco.typescript.typescriptDefaults, monaco.typescript.javascriptDefaults]) defaults.setDiagnosticsOptions({ noSemanticValidation: true })
    const root: HTMLElement = document.documentElement
    this.editor = monaco.editor.create(host, {
      model: null,
      theme: applyTheme({ root }),
      readOnly: true,
      automaticLayout: false,
      minimap: { enabled: true },
      renderWhitespace: 'selection',
      scrollBeyondLastLine: false,
      fontFamily: getComputedStyle(root).getPropertyValue('--slo-font-mono').trim() || undefined,
      fontSize: 12.5
    })
    const resizes: ResizeObserver = new ResizeObserver((): void => this.layout())
    resizes.observe(host)
    const themeChanges: MutationObserver = new MutationObserver((): void => void applyTheme({ root }))
    themeChanges.observe(root, { attributes: true, attributeFilter: ['data-theme'] })
    this.observers = [resizes, themeChanges]
  }

  /** Adds a document; it stays hidden until {@link showDocument}. Opening a known id replaces that document. */
  openDocument({ documentId, text, languageName, isReadOnly }: {
    readonly documentId: string
    readonly text: string
    readonly languageName: string | null
    readonly isReadOnly: boolean
  }): void {
    this.closeDocument({ documentId })
    // The id ends with the file's path, so the TypeScript worker sees `.tsx` and parses JSX.
    const uri: monaco.Uri = monaco.Uri.from({ scheme: 'slo-document', path: `/${documentId}` })
    const model: monaco.editor.ITextModel = monaco.editor.createModel(text, languageName ?? 'plaintext', uri)
    this.documents.set(documentId, { model, isReadOnly, viewState: null, revealedLineDecorationIds: [] })
  }

  /** Shows one document where the user left it; null empties the view. An unknown id empties it too. */
  showDocument({ documentId }: { readonly documentId: string | null }): void {
    this.rememberShownViewState()
    const next: SurfaceDocument | undefined = documentId === null ? undefined : this.documents.get(documentId)
    this.shownId = next === undefined ? null : documentId
    this.editor.setModel(next?.model ?? null)
    if (next === undefined) return
    this.editor.updateOptions({ readOnly: next.isReadOnly })
    if (next.viewState !== null) this.editor.restoreViewState(next.viewState)
  }

  closeDocument({ documentId }: { readonly documentId: string }): void {
    const closing: SurfaceDocument | undefined = this.documents.get(documentId)
    if (closing === undefined) return
    if (this.shownId === documentId) this.showDocument({ documentId: null })
    this.documents.delete(documentId)
    closing.model.dispose()
  }

  /**
   * Marks a 1-based line (clamped to the file) and, when its document is shown, centres it and puts the cursor
   * there. The workspace always shows a document before revealing a line in it.
   */
  revealLine({ documentId, line }: { readonly documentId: string; readonly line: number }): void {
    const target: SurfaceDocument | undefined = this.documents.get(documentId)
    if (target === undefined) return
    const lineNumber: number = target.model.validatePosition({ lineNumber: line, column: 1 }).lineNumber
    target.revealedLineDecorationIds = target.model.deltaDecorations(target.revealedLineDecorationIds, [
      { range: new monaco.Range(lineNumber, 1, lineNumber, 1), options: { isWholeLine: true, className: 'monaco-revealed-line' } }
    ])
    if (this.shownId !== documentId) return
    this.editor.setPosition({ lineNumber, column: 1 })
    this.editor.revealLineInCenter(lineNumber)
  }

  /** Re-measures the host. Runs by itself on every host resize; Monaco's own polling is off. */
  layout(): void {
    this.editor.layout()
  }

  dispose(): void {
    for (const observer of this.observers) observer.disconnect()
    this.editor.dispose()
    for (const { model } of this.documents.values()) model.dispose()
    this.documents.clear()
    this.shownId = null
  }

  private rememberShownViewState(): void {
    const shown: SurfaceDocument | undefined = this.shownId === null ? undefined : this.documents.get(this.shownId)
    if (shown !== undefined) shown.viewState = this.editor.saveViewState()
  }
}

/**
 * Defines the Monaco theme of the app's current colour scheme from the palette the page resolves now, and makes it
 * Monaco's theme. Monaco themes are global, so this re-themes every editor at once.
 *
 * @returns {string} The theme's name.
 */
function applyTheme({ root }: { readonly root: HTMLElement }): string {
  const scheme: ColorScheme = colorSchemeOf({ root })
  const themeName: string = THEME_NAME_BY_SCHEME[scheme]
  monaco.editor.defineTheme(themeName, monacoThemeOf({ scheme, palette: readCodePalette({ root }) }))
  monaco.editor.setTheme(themeName)
  return themeName
}
