import type { CodeEditorEngine, DiffSide, DiffViewLayout } from '../../src/renderer/src/editor/codeEditorEngine'

/** One document's text history: each entry is a content version and its text; the last one is shown. */
interface FakeDocument {
  readonly view: HTMLPreElement
  readonly history: { readonly contentVersion: number; readonly text: string }[]
}

type DocumentListener = (event: { readonly documentId: string }) => void

/**
 * The jsdom stand-in for `MonacoEngine` (114 §8.4). Monaco does not run under jsdom (it needs `CSS.escape`, layout
 * and workers), so editor tests draw each document as a `<pre>` whose text and data attributes the tests read:
 * `data-document-id`, `data-language-name`, `data-read-only`, `data-revealed-line` and `data-caret-line` (1-based).
 * The real engine is proven by `scripts/cspSmoke.mjs`.
 *
 * 114.a.5: {@link typeText}, {@link undo} and {@link requestSave} stand in for the user's keys. Content versions
 * behave like Monaco's alternative version id: an undo returns to the earlier number.
 *
 * 114.a.6: the diff view is one `.fake-diff` element with `data-layout`, `data-original-label`, `data-modified-label`
 * and `data-language-name`, holding a `pre[data-side="original"]` and a `pre[data-side="modified"]`. The host carries
 * `data-word-wrap`.
 */
export class FakeCodeEditorEngine implements CodeEditorEngine {
  /** The engine started last; app tests reach the one the app built through it. */
  static latest: FakeCodeEditorEngine | null = null
  private host: HTMLElement | null = null
  private readonly documents: Map<string, FakeDocument> = new Map()
  private readonly changeListeners: Set<DocumentListener> = new Set()
  private readonly saveListeners: Set<DocumentListener> = new Set()
  private lastContentVersion: number = 0
  private diffView: HTMLElement | null = null

  async start({ host }: { readonly host: HTMLElement }): Promise<void> {
    this.host = host
    FakeCodeEditorEngine.latest = this
  }

  openDocument({ documentId, text, languageName, isReadOnly }: Parameters<CodeEditorEngine['openDocument']>[0]): void {
    const view: HTMLPreElement = document.createElement('pre')
    view.textContent = text
    view.hidden = true
    Object.assign(view.dataset, { documentId, languageName: languageName ?? '', readOnly: String(isReadOnly), caretLine: '1' })
    this.documents.set(documentId, { view, history: [{ contentVersion: this.nextContentVersion(), text }] })
    this.host?.append(view)
  }

  showDocument({ documentId }: { readonly documentId: string | null }): void {
    for (const [id, { view }] of this.documents) view.hidden = id !== documentId
    if (this.diffView !== null) this.diffView.hidden = true
  }

  showDiff({ original, modified, layout }: { readonly original: DiffSide; readonly modified: DiffSide; readonly layout: DiffViewLayout }): void {
    for (const { view } of this.documents.values()) view.hidden = true
    const sides: HTMLPreElement[] = [original, modified].map((side: DiffSide, index: number): HTMLPreElement => {
      const pre: HTMLPreElement = document.createElement('pre')
      pre.dataset.side = index === 0 ? 'original' : 'modified'
      pre.textContent = side.text
      return pre
    })
    const view: HTMLElement = this.diffView ?? document.createElement('div')
    view.className = 'fake-diff'
    view.hidden = false
    Object.assign(view.dataset, { layout, originalLabel: original.label, modifiedLabel: modified.label, languageName: modified.languageName ?? '' })
    view.replaceChildren(...sides)
    if (this.diffView === null) this.host?.append(view)
    this.diffView = view
  }

  setWordWrap({ isOn }: { readonly isOn: boolean }): void {
    if (this.host !== null) this.host.dataset.wordWrap = String(isOn)
  }

  closeDocument({ documentId }: { readonly documentId: string }): void {
    this.documents.get(documentId)?.view.remove()
    this.documents.delete(documentId)
  }

  revealLine({ documentId, line }: { readonly documentId: string; readonly line: number }): void {
    const view: HTMLPreElement | undefined = this.documents.get(documentId)?.view
    if (view !== undefined) Object.assign(view.dataset, { revealedLine: String(line), caretLine: String(line) })
  }

  layout(): void {}

  dispose(): void {
    this.diffView?.remove()
    this.diffView = null
    for (const { view } of this.documents.values()) view.remove()
    this.documents.clear()
    this.changeListeners.clear()
    this.saveListeners.clear()
  }

  setReadOnly({ documentId, isReadOnly }: { readonly documentId: string; readonly isReadOnly: boolean }): void {
    const view: HTMLPreElement | undefined = this.documents.get(documentId)?.view
    if (view !== undefined) view.dataset.readOnly = String(isReadOnly)
  }

  readText({ documentId }: { readonly documentId: string }): string {
    return this.requireDocument({ documentId }).history.at(-1)?.text ?? ''
  }

  contentVersion({ documentId }: { readonly documentId: string }): number {
    return this.requireDocument({ documentId }).history.at(-1)?.contentVersion ?? 0
  }

  replaceText({ documentId, text, mapLine }: Parameters<CodeEditorEngine['replaceText']>[0]): void {
    const { view } = this.requireDocument({ documentId })
    view.dataset.caretLine = String(mapLine(Number(view.dataset.caretLine)))
    this.pushText({ documentId, text })
  }

  onDidChangeContent(listener: DocumentListener): () => void {
    this.changeListeners.add(listener)
    return (): void => void this.changeListeners.delete(listener)
  }

  onSaveRequested(listener: DocumentListener): () => void {
    this.saveListeners.add(listener)
    return (): void => void this.saveListeners.delete(listener)
  }

  /** The user types: the document's whole text becomes `text`, as one edit. */
  typeText({ documentId, text }: { readonly documentId: string; readonly text: string }): void {
    this.pushText({ documentId, text })
  }

  /** The user undoes the last edit. */
  undo({ documentId }: { readonly documentId: string }): void {
    const { view, history } = this.requireDocument({ documentId })
    if (history.length < 2) return
    history.pop()
    view.textContent = history.at(-1)?.text ?? ''
    this.emit({ listeners: this.changeListeners, documentId })
  }

  /** The user presses ⌘S inside the editor. */
  requestSave({ documentId }: { readonly documentId: string }): void {
    this.emit({ listeners: this.saveListeners, documentId })
  }

  private pushText({ documentId, text }: { readonly documentId: string; readonly text: string }): void {
    const { view, history } = this.requireDocument({ documentId })
    history.push({ contentVersion: this.nextContentVersion(), text })
    view.textContent = text
    this.emit({ listeners: this.changeListeners, documentId })
  }

  private nextContentVersion(): number {
    this.lastContentVersion += 1
    return this.lastContentVersion
  }

  private emit({ listeners, documentId }: { readonly listeners: Set<DocumentListener>; readonly documentId: string }): void {
    for (const listener of [...listeners]) listener({ documentId })
  }

  private requireDocument({ documentId }: { readonly documentId: string }): FakeDocument {
    const found: FakeDocument | undefined = this.documents.get(documentId)
    if (found === undefined) throw new Error(`No document ${documentId}`)
    return found
  }
}
