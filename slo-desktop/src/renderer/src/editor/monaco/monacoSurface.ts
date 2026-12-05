import * as monaco from 'monaco-editor'
import type { CaretReport, DiffSide, DiffViewLayout } from '../codeEditorEngine'
import { colorSchemeOf, monacoThemeOf, readCodePalette, type ColorScheme } from './monacoTheme'
import { installMonacoWorkers } from './monacoWorkers'

/** One open file: its Monaco model, where the user left it, and the mark of the last revealed line. */
interface SurfaceDocument {
  readonly model: monaco.editor.ITextModel
  isReadOnly: boolean
  /** The model's content-change subscription, disposed with the document. */
  readonly contentSubscription: monaco.IDisposable
  /** Null until the user leaves the document for another one. */
  viewState: monaco.editor.ICodeEditorViewState | null
  /** The decoration marking the last revealed line; empty before the first reveal. */
  revealedLineDecorationIds: string[]
}

type DocumentEventListener = (event: { readonly documentId: string }) => void

/** The diff view (114.a.6): a second editor in the same host, made on first use, and the two models it compares. */
interface SurfaceDiff {
  readonly host: HTMLElement
  readonly editor: monaco.editor.IStandaloneDiffEditor
  models: { readonly original: monaco.editor.ITextModel; readonly modified: monaco.editor.ITextModel } | null
}

/** The Monaco theme names of the app's colour schemes. */
const THEME_NAME_BY_SCHEME: Readonly<Record<ColorScheme, string>> = { light: 'slo-light', dark: 'slo-dark' }

/**
 * The loaded Monaco editor behind `MonacoEngine` (114 §6.5.2). This module, and `monaco-editor` with it, is the lazy
 * chunk: `MonacoEngine.start` imports it the first time the editor opens, so Monaco never slows the chat start.
 *
 * WHAT: One editor view in `host`; one model per open document; the view swaps models and keeps each one's scroll
 * and cursor. It re-measures when `host` resizes and re-themes when the app's `data-theme` changes. It reports every
 * content change and ⌘S (an editor action, so it also appears in the command palette) to its owner (114.a.5).
 * 114.a.6: a read-only diff editor beside it in the same host, shown in its place by {@link showDiff} until the next
 * {@link showDocument}; its two models are replaced on every diff, never kept. 114.b.E: reports the caret and the
 * shown model's indentation (detected by Monaco from the text) whenever the caret moves or another document shows.
 * WHO: Only `MonacoEngine`, and `scripts/cspSmoke.mjs`, which imports this chunk to open a file in the built page.
 * WHEN: From the first open of the editor until the window closes.
 */
export class MonacoSurface {
  private readonly host: HTMLElement
  /** The code editor's own element; hidden while the diff shows. */
  private readonly codeHost: HTMLElement
  private readonly editor: monaco.editor.IStandaloneCodeEditor
  private diff: SurfaceDiff | null = null
  private wordWrap: 'on' | 'off' = 'off'
  private readonly documents: Map<string, SurfaceDocument> = new Map()
  private shownId: string | null = null
  private readonly observers: ReadonlyArray<{ disconnect(): void }>
  private readonly onContentChanged: DocumentEventListener
  private readonly onCaretMoved: (caret: CaretReport) => void
  private readonly saveAction: monaco.IDisposable

  /**
   * Creates the editor inside `host`.
   *
   * @param {{ host: HTMLElement; onContentChanged?: Function; onSaveRequested?: Function; onCaretMoved?: Function }}
   * options - The element Monaco fills (its size is the editor's size), and who hears about edits, ⌘S and (114.b.E)
   * caret moves of a document.
   */
  constructor({
    host,
    onContentChanged = (): void => undefined,
    onSaveRequested = (): void => undefined,
    onCaretMoved = (): void => undefined
  }: {
    readonly host: HTMLElement
    readonly onContentChanged?: DocumentEventListener
    readonly onSaveRequested?: DocumentEventListener
    readonly onCaretMoved?: (caret: CaretReport) => void
  }) {
    this.onContentChanged = onContentChanged
    this.onCaretMoved = onCaretMoved
    this.host = host
    this.codeHost = appendPane({ host, className: 'monaco-host__pane' })
    installMonacoWorkers()
    // Imports cannot resolve inside a single file, so semantic diagnostics would mark every import as missing.
    for (const defaults of [monaco.typescript.typescriptDefaults, monaco.typescript.javascriptDefaults]) defaults.setDiagnosticsOptions({ noSemanticValidation: true })
    const root: HTMLElement = document.documentElement
    this.editor = monaco.editor.create(this.codeHost, {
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
    this.saveAction = this.editor.addAction({
      id: 'slo.save',
      label: 'Save',
      keybindings: [monaco.KeyMod.CtrlCmd | monaco.KeyCode.KeyS],
      run: (): void => {
        if (this.shownId !== null) onSaveRequested({ documentId: this.shownId })
      }
    })
    // Disposed with the editor. Showing another document moves the caret too (setModel), so one listener covers both.
    this.editor.onDidChangeCursorPosition((): void => this.reportCaret())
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
    const contentSubscription: monaco.IDisposable = model.onDidChangeContent((): void => this.onContentChanged({ documentId }))
    this.documents.set(documentId, { model, isReadOnly, contentSubscription, viewState: null, revealedLineDecorationIds: [] })
  }

  /** Shows one document where the user left it; null empties the view. An unknown id empties it too. */
  showDocument({ documentId }: { readonly documentId: string | null }): void {
    this.showPane({ isDiff: false })
    this.rememberShownViewState()
    const next: SurfaceDocument | undefined = documentId === null ? undefined : this.documents.get(documentId)
    this.shownId = next === undefined ? null : documentId
    this.editor.setModel(next?.model ?? null)
    if (next === undefined) return
    this.editor.updateOptions({ readOnly: next.isReadOnly })
    if (next.viewState !== null) this.editor.restoreViewState(next.viewState)
    this.reportCaret()
  }

  closeDocument({ documentId }: { readonly documentId: string }): void {
    const closing: SurfaceDocument | undefined = this.documents.get(documentId)
    if (closing === undefined) return
    if (this.shownId === documentId) this.showDocument({ documentId: null })
    this.documents.delete(documentId)
    closing.contentSubscription.dispose()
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

  // 114.a.5
  setReadOnly({ documentId, isReadOnly }: { readonly documentId: string; readonly isReadOnly: boolean }): void {
    const target: SurfaceDocument | undefined = this.documents.get(documentId)
    if (target === undefined) return
    target.isReadOnly = isReadOnly
    if (this.shownId === documentId) this.editor.updateOptions({ readOnly: isReadOnly })
  }

  readText({ documentId }: { readonly documentId: string }): string {
    return this.requireDocument({ documentId }).model.getValue()
  }

  /** Monaco's alternative version id: an undo back to earlier content returns the earlier number. */
  contentVersion({ documentId }: { readonly documentId: string }): number {
    return this.requireDocument({ documentId }).model.getAlternativeVersionId()
  }

  /**
   * Replaces the whole text as one edit on the undo stack (so ⌘Z brings the user's view of the old text back), then
   * puts the caret on `mapLine(caret line)`. A hidden document gets the mapped caret in its saved view state.
   */
  replaceText({ documentId, text, mapLine }: { readonly documentId: string; readonly text: string; readonly mapLine: (line: number) => number }): void {
    const target: SurfaceDocument = this.requireDocument({ documentId })
    const isShown: boolean = this.shownId === documentId
    const caret: monaco.IPosition = (isShown ? this.editor.getPosition() : target.viewState?.cursorState[0]?.position) ?? { lineNumber: 1, column: 1 }
    target.model.pushStackElement()
    target.model.pushEditOperations([], [{ range: target.model.getFullModelRange(), text }], (): null => null)
    target.model.pushStackElement()
    const mapped: monaco.IPosition = target.model.validatePosition({ lineNumber: mapLine(caret.lineNumber), column: caret.column })
    if (isShown) {
      this.editor.setPosition(mapped)
      this.editor.revealLineInCenterIfOutsideViewport(mapped.lineNumber)
    } else if (target.viewState !== null) {
      target.viewState = {
        ...target.viewState,
        cursorState: [{ inSelectionMode: false, selectionStart: mapped, position: mapped }]
      }
    }
  }

  // 114.a.6
  /** Shows a read-only diff of two texts in place of the document view. A repeat call replaces both texts. */
  showDiff({ original, modified, layout }: { readonly original: DiffSide; readonly modified: DiffSide; readonly layout: DiffViewLayout }): void {
    const diff: SurfaceDiff = this.diff ?? this.createDiff()
    const previous: SurfaceDiff['models'] = diff.models
    diff.models = { original: createDiffModel({ side: original }), modified: createDiffModel({ side: modified }) }
    diff.editor.updateOptions({ renderSideBySide: layout === 'side_by_side', wordWrap: this.wordWrap })
    diff.editor.setModel(diff.models)
    previous?.original.dispose()
    previous?.modified.dispose()
    this.showPane({ isDiff: true })
  }

  setWordWrap({ isOn }: { readonly isOn: boolean }): void {
    this.wordWrap = isOn ? 'on' : 'off'
    this.editor.updateOptions({ wordWrap: this.wordWrap })
    this.diff?.editor.updateOptions({ wordWrap: this.wordWrap })
  }

  /** Re-measures the host. Runs by itself on every host resize; Monaco's own polling is off. */
  layout(): void {
    this.editor.layout()
    this.diff?.editor.layout()
  }

  dispose(): void {
    for (const observer of this.observers) observer.disconnect()
    this.saveAction.dispose()
    this.editor.dispose()
    this.diff?.editor.dispose()
    this.diff?.models?.original.dispose()
    this.diff?.models?.modified.dispose()
    this.diff = null
    for (const { model, contentSubscription } of this.documents.values()) {
      contentSubscription.dispose()
      model.dispose()
    }
    this.documents.clear()
    this.shownId = null
  }

  private createDiff(): SurfaceDiff {
    const host: HTMLElement = appendPane({ host: this.host, className: 'monaco-host__pane' })
    const editor: monaco.editor.IStandaloneDiffEditor = monaco.editor.createDiffEditor(host, {
      readOnly: true,
      originalEditable: false,
      automaticLayout: false,
      // The Inline toggle decides the layout; Monaco must not switch to inline by itself in a narrow panel.
      useInlineViewWhenSpaceIsLimited: false,
      renderOverviewRuler: true,
      scrollBeyondLastLine: false,
      fontFamily: getComputedStyle(document.documentElement).getPropertyValue('--slo-font-mono').trim() || undefined,
      fontSize: 12.5
    })
    this.diff = { host, editor, models: null }
    return this.diff
  }

  /** Shows the code editor or the diff editor, never both, and measures the one shown. */
  private showPane({ isDiff }: { readonly isDiff: boolean }): void {
    this.codeHost.hidden = isDiff
    if (this.diff !== null) this.diff.host.hidden = !isDiff
    this.layout()
  }

  // 114.b.E
  /** Tells the owner where the caret of the shown document is and how that document indents. */
  private reportCaret(): void {
    const position: monaco.Position | null = this.editor.getPosition()
    const model: monaco.editor.ITextModel | null = this.editor.getModel()
    if (this.shownId === null || position === null || model === null) return
    const { insertSpaces, tabSize } = model.getOptions()
    this.onCaretMoved({
      documentId: this.shownId,
      line: position.lineNumber,
      column: position.column,
      indentation: { usesTabs: !insertSpaces, size: tabSize }
    })
  }

  private requireDocument({ documentId }: { readonly documentId: string }): SurfaceDocument {
    const found: SurfaceDocument | undefined = this.documents.get(documentId)
    if (found === undefined) throw new Error('The editor has no such document.')
    return found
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

/**
 * One child of the host that an editor fills, as large as the host. Sized through CSSOM, not app CSS, so the surface
 * works in any host (the CSP smoke mounts it in a bare element). `hidden` hides it with the browser's own rule.
 */
function appendPane({ host, className }: { readonly host: HTMLElement; readonly className: string }): HTMLElement {
  const pane: HTMLElement = document.createElement('div')
  pane.className = className
  pane.style.setProperty('width', '100%')
  pane.style.setProperty('height', '100%')
  host.append(pane)
  return pane
}

/** Diff models made so far; it makes each diff model's URI unique. */
let diffModelCount: number = 0

/**
 * A model for one side of a diff. Its URI holds a counter and the side's label, so it never collides with an open
 * document's model (`slo-document:`) or a previous diff's model still being disposed.
 */
function createDiffModel({ side }: { readonly side: DiffSide }): monaco.editor.ITextModel {
  diffModelCount += 1
  const uri: monaco.Uri = monaco.Uri.from({ scheme: 'slo-diff', path: `/${diffModelCount}/${side.label}` })
  return monaco.editor.createModel(side.text, side.languageName ?? 'plaintext', uri)
}
