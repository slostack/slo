/**
 * The editor engine port (114.a.4 §6.5.2): the seam between the editor's state and whatever draws code.
 * `MonacoEngine` (`editor/monaco/`) is the only adapter in the app, so nothing else in the editor imports Monaco;
 * tests use a jsdom stand-in (`tests/fixtures/fakeCodeEditorEngine.ts`). 114.a.5 and 114.a.6 add `replaceText`,
 * `readText`, change and save listeners, `setWordWrap` and `showDiff`.
 */
export interface CodeEditorEngine {
  /** Loads the engine (a dynamic import of Monaco) into `host`. Idempotent. */
  start(options: { readonly host: HTMLElement }): Promise<void>
  /** Creates a document. `languageName` is a Monaco language id (`languageNameOf`); null is plain text. */
  openDocument(options: {
    readonly documentId: string
    readonly text: string
    readonly languageName: string | null
    readonly isReadOnly: boolean
  }): void
  /** Shows one document and hides the others; null shows none (a worktree without open files). */
  showDocument(options: { readonly documentId: string | null }): void
  closeDocument(options: { readonly documentId: string }): void
  /** Scrolls a 1-based line into view and marks it. */
  revealLine(options: { readonly documentId: string; readonly line: number }): void
  /** Re-measures after the panel was resized. */
  layout(): void
  dispose(): void
}
