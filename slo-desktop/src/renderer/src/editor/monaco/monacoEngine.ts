import type { CaretReport, CodeEditorEngine, DiffSide, DiffViewLayout } from '../codeEditorEngine'
import type { MonacoSurface } from './monacoSurface'

type DocumentListener = (event: { readonly documentId: string }) => void
type CaretListener = (caret: CaretReport) => void

/**
 * The Monaco adapter of the editor engine port (114 §6.5.2). It is the lazy-load boundary: this class is in the
 * app's first chunk, while `MonacoSurface` and `monaco-editor` are imported by {@link start} the first time the
 * editor opens, so Monaco costs the chat start nothing. Every other call goes to the loaded surface.
 *
 * The change and save listeners live here, not in the surface, so the controller can subscribe before Monaco loads.
 */
export class MonacoEngine implements CodeEditorEngine {
  /** Null until {@link start} resolves, and again after {@link dispose}. */
  private surface: MonacoSurface | null = null
  private host: HTMLElement | null = null
  private readonly changeListeners: Set<DocumentListener> = new Set()
  private readonly saveListeners: Set<DocumentListener> = new Set()
  /** 114.b.E */
  private readonly caretListeners: Set<CaretListener> = new Set()
  /** Wrap chosen before Monaco loaded is applied when it does (114.a.6). */
  private isWordWrapOn: boolean = false

  async start({ host }: { readonly host: HTMLElement }): Promise<void> {
    if (this.surface !== null) return
    const { MonacoSurface: Surface } = await import('./monacoSurface')
    if (this.surface !== null) return
    const surfaceHost: HTMLElement = document.createElement('div')
    surfaceHost.className = 'monaco-host'
    host.append(surfaceHost)
    this.host = surfaceHost
    this.surface = new Surface({
      host: surfaceHost,
      onContentChanged: (event: { readonly documentId: string }): void => emit({ listeners: this.changeListeners, event }),
      onSaveRequested: (event: { readonly documentId: string }): void => emit({ listeners: this.saveListeners, event }),
      onCaretMoved: (caret: CaretReport): void => {
        for (const listener of [...this.caretListeners]) listener(caret)
      }
    })
    if (this.isWordWrapOn) this.surface.setWordWrap({ isOn: true })
  }

  openDocument(options: Parameters<CodeEditorEngine['openDocument']>[0]): void {
    this.requireSurface().openDocument(options)
  }

  showDocument(options: { readonly documentId: string | null }): void {
    this.requireSurface().showDocument(options)
  }

  closeDocument(options: { readonly documentId: string }): void {
    this.requireSurface().closeDocument(options)
  }

  revealLine(options: { readonly documentId: string; readonly line: number }): void {
    this.requireSurface().revealLine(options)
  }

  layout(): void {
    this.surface?.layout()
  }

  // 114.a.5
  setReadOnly(options: { readonly documentId: string; readonly isReadOnly: boolean }): void {
    this.requireSurface().setReadOnly(options)
  }

  readText(options: { readonly documentId: string }): string {
    return this.requireSurface().readText(options)
  }

  contentVersion(options: { readonly documentId: string }): number {
    return this.requireSurface().contentVersion(options)
  }

  replaceText(options: Parameters<CodeEditorEngine['replaceText']>[0]): void {
    this.requireSurface().replaceText(options)
  }

  // 114.a.6
  showDiff(options: { readonly original: DiffSide; readonly modified: DiffSide; readonly layout: DiffViewLayout }): void {
    this.requireSurface().showDiff(options)
  }

  setWordWrap(options: { readonly isOn: boolean }): void {
    this.isWordWrapOn = options.isOn
    this.surface?.setWordWrap(options)
  }

  onDidChangeContent(listener: DocumentListener): () => void {
    this.changeListeners.add(listener)
    return (): void => void this.changeListeners.delete(listener)
  }

  onSaveRequested(listener: DocumentListener): () => void {
    this.saveListeners.add(listener)
    return (): void => void this.saveListeners.delete(listener)
  }

  // 114.b.E
  onDidMoveCaret(listener: CaretListener): () => void {
    this.caretListeners.add(listener)
    return (): void => void this.caretListeners.delete(listener)
  }

  dispose(): void {
    this.surface?.dispose()
    this.host?.remove()
    this.surface = null
    this.host = null
    this.changeListeners.clear()
    this.saveListeners.clear()
    this.caretListeners.clear()
  }

  private requireSurface(): MonacoSurface {
    if (this.surface === null) throw new Error('MonacoEngine.start must finish before a document is used.')
    return this.surface
  }
}

function emit({ listeners, event }: { readonly listeners: ReadonlySet<DocumentListener>; readonly event: { readonly documentId: string } }): void {
  for (const listener of [...listeners]) listener(event)
}
