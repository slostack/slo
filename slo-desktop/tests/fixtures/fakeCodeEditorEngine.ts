import type { CodeEditorEngine } from '../../src/renderer/src/editor/codeEditorEngine'

/**
 * The jsdom stand-in for `MonacoEngine` (114 §8.4). Monaco does not run under jsdom (it needs `CSS.escape`, layout
 * and workers), so editor tests draw each document as a `<pre>` whose text and data attributes the tests read:
 * `data-document-id`, `data-language-name`, `data-read-only` and `data-revealed-line` (1-based). The real engine
 * is proven by `scripts/cspSmoke.mjs`.
 */
export class FakeCodeEditorEngine implements CodeEditorEngine {
  private host: HTMLElement | null = null
  private readonly views: Map<string, HTMLPreElement> = new Map()

  async start({ host }: { readonly host: HTMLElement }): Promise<void> {
    this.host = host
  }

  openDocument({ documentId, text, languageName, isReadOnly }: Parameters<CodeEditorEngine['openDocument']>[0]): void {
    const view: HTMLPreElement = document.createElement('pre')
    view.textContent = text
    view.hidden = true
    Object.assign(view.dataset, { documentId, languageName: languageName ?? '', readOnly: String(isReadOnly) })
    this.views.set(documentId, view)
    this.host?.append(view)
  }

  showDocument({ documentId }: { readonly documentId: string | null }): void {
    for (const [id, view] of this.views) view.hidden = id !== documentId
  }

  closeDocument({ documentId }: { readonly documentId: string }): void {
    this.views.get(documentId)?.remove()
    this.views.delete(documentId)
  }

  revealLine({ documentId, line }: { readonly documentId: string; readonly line: number }): void {
    const view: HTMLPreElement | undefined = this.views.get(documentId)
    if (view !== undefined) view.dataset.revealedLine = String(line)
  }

  layout(): void {}

  dispose(): void {
    for (const view of this.views.values()) view.remove()
    this.views.clear()
  }
}
