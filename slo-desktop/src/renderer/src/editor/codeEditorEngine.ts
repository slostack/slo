/**
 * The editor engine port (114.a.4 §6.5.2): the seam between the editor's state and whatever draws code.
 * `MonacoEngine` (`editor/monaco/`) is the only adapter in the app, so nothing else in the editor imports Monaco;
 * tests use a jsdom stand-in (`tests/fixtures/fakeCodeEditorEngine.ts`). 114.a.5 adds editing: text in and out,
 * content versions, change and save listeners. 114.a.6 adds `showDiff` and `setWordWrap`. 114.b.E adds the optional
 * caret report for the status bar; an engine without it leaves the status bar's caret and indentation blank.
 */

// 114.a.6
/** How the diff view lays out its two sides. */
export type DiffViewLayout = 'side_by_side' | 'inline'

/** One side of the diff view. `label` names it for the user ("HEAD", "Working tree", "Not in HEAD", …). */
export interface DiffSide {
  readonly text: string
  /** A Monaco language id (`languageNameOf`); null is plain text. */
  readonly languageName: string | null
  readonly label: string
}

// 114.b.E
/** How a document indents: what one Tab key press inserts. */
export interface DocumentIndentation {
  /** True when Tab inserts a tab character; false when it inserts spaces. */
  readonly usesTabs: boolean
  /** Columns per indentation level (the tab size, or the number of spaces). */
  readonly size: number
}

/** Where the caret of the shown document is, and how that document indents (the status bar's first two items). */
export interface CaretReport {
  readonly documentId: string
  /** 1-based. */
  readonly line: number
  /** 1-based, in characters. */
  readonly column: number
  readonly indentation: DocumentIndentation
}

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

  // 114.a.5
  /** Lets the user type in a document, or stops it (a reload that made the file read-only). */
  setReadOnly(options: { readonly documentId: string; readonly isReadOnly: boolean }): void
  /** The document's whole text as the user sees it. */
  readText(options: { readonly documentId: string }): string
  /**
   * A number naming the document's content. Every edit gives a new one; an undo back to earlier content gives the
   * earlier number again (Monaco's alternative version id), so a document is clean again after undoing to its
   * saved text without comparing whole texts on every keystroke.
   */
  contentVersion(options: { readonly documentId: string }): number
  /**
   * Replaces the whole text as one undoable edit (a reload from disk) and moves the caret to `mapLine(caretLine)`,
   * revealing it if it left the view, so the caret stays near the same content.
   */
  replaceText(options: { readonly documentId: string; readonly text: string; readonly mapLine: (line: number) => number }): void
  /** Called after every content change of any document, typed or replaced. Returns the unsubscribe function. */
  onDidChangeContent(listener: (event: { readonly documentId: string }) => void): () => void
  /** Called when the user asks to save the shown document (⌘S inside the editor). Returns the unsubscribe function. */
  onSaveRequested(listener: (event: { readonly documentId: string }) => void): () => void

  // 114.a.6
  /**
   * Shows a read-only diff of two texts in place of the document view, until the next {@link showDocument}. Calling
   * it again replaces the texts or changes the layout.
   */
  showDiff(options: { readonly original: DiffSide; readonly modified: DiffSide; readonly layout: DiffViewLayout }): void
  /** Wraps long lines in the document and diff views, or stops wrapping them. */
  setWordWrap(options: { readonly isOn: boolean }): void

  // 114.b.E
  /**
   * Called when the caret of the shown document moves, and when another document is shown. Optional, so an engine
   * written before 114.b.E still fits the port. Returns the unsubscribe function.
   */
  onDidMoveCaret?(listener: (caret: CaretReport) => void): () => void
}
