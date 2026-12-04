import type { CodeEditorEngine } from '../codeEditorEngine'
import type { MonacoSurface } from './monacoSurface'

/**
 * The Monaco adapter of the editor engine port (114 §6.5.2). It is the lazy-load boundary: this class is in the
 * app's first chunk, while `MonacoSurface` and `monaco-editor` are imported by {@link start} the first time the
 * editor opens, so Monaco costs the chat start nothing. Every other call goes to the loaded surface.
 *
 * Every document is shown read-only in 114.a.4 (the workspace passes `isReadOnly: true`); 114.a.5 lifts it.
 */
export class MonacoEngine implements CodeEditorEngine {
  /** Null until {@link start} resolves, and again after {@link dispose}. */
  private surface: MonacoSurface | null = null
  private host: HTMLElement | null = null

  async start({ host }: { readonly host: HTMLElement }): Promise<void> {
    if (this.surface !== null) return
    const { MonacoSurface: Surface } = await import('./monacoSurface')
    if (this.surface !== null) return
    const surfaceHost: HTMLElement = document.createElement('div')
    surfaceHost.className = 'monaco-host'
    host.append(surfaceHost)
    this.host = surfaceHost
    this.surface = new Surface({ host: surfaceHost })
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

  dispose(): void {
    this.surface?.dispose()
    this.host?.remove()
    this.surface = null
    this.host = null
  }

  private requireSurface(): MonacoSurface {
    if (this.surface === null) throw new Error('MonacoEngine.start must finish before a document is used.')
    return this.surface
  }
}
