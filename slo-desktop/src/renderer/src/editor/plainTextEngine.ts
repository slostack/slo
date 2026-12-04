import type { CodeEditorEngine } from './codeEditorEngine'

/** Line height used when the computed style gives none (jsdom, or before the stylesheet applies). */
const FALLBACK_LINE_HEIGHT_PX: number = 18

/**
 * PR 1's engine: each document is a read-only `<pre>`. Text is set with `textContent`, so file content is never
 * parsed as HTML. The revealed line is marked through the `--revealed-line` custom property (CSSOM, allowed by
 * `style-src 'self'`), which `styles/editor.css` turns into a highlight bar.
 */
export class PlainTextEngine implements CodeEditorEngine {
  private surface: HTMLElement | null = null
  private readonly documents: Map<string, HTMLPreElement> = new Map()

  async start({ host }: { readonly host: HTMLElement }): Promise<void> {
    if (this.surface !== null) return
    const surface: HTMLElement = document.createElement('div')
    surface.className = 'code-surface'
    host.append(surface)
    this.surface = surface
  }

  openDocument({ documentId, text }: { readonly documentId: string; readonly text: string }): void {
    const view: HTMLPreElement = document.createElement('pre')
    view.className = 'code-surface__document'
    view.dataset.documentId = documentId
    view.tabIndex = 0
    view.textContent = text
    view.hidden = true
    this.documents.set(documentId, view)
    this.requireSurface().append(view)
  }

  showDocument({ documentId }: { readonly documentId: string | null }): void {
    for (const [id, view] of this.documents) view.hidden = id !== documentId
  }

  closeDocument({ documentId }: { readonly documentId: string }): void {
    this.documents.get(documentId)?.remove()
    this.documents.delete(documentId)
  }

  revealLine({ documentId, line }: { readonly documentId: string; readonly line: number }): void {
    const view: HTMLPreElement | undefined = this.documents.get(documentId)
    if (view === undefined) return
    const lineIndex: number = Math.max(0, line - 1)
    view.style.setProperty('--revealed-line', String(lineIndex))
    view.classList.add('code-surface__document--revealed')
    view.scrollTop = Math.max(0, (lineIndex - 3) * lineHeightPxOf({ view }))
  }

  layout(): void {
    // A `<pre>` reflows by itself.
  }

  dispose(): void {
    this.surface?.remove()
    this.surface = null
    this.documents.clear()
  }

  private requireSurface(): HTMLElement {
    if (this.surface === null) throw new Error('PlainTextEngine.start must run before a document opens.')
    return this.surface
  }
}

function lineHeightPxOf({ view }: { readonly view: HTMLElement }): number {
  const lineHeightPx: number = Number.parseFloat(getComputedStyle(view).lineHeight)
  return Number.isFinite(lineHeightPx) && lineHeightPx > 0 ? lineHeightPx : FALLBACK_LINE_HEIGHT_PX
}
