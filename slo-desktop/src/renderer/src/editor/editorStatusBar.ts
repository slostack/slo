import type { LineEnding, ReadOnlyReason } from '../../../shared/contract'
import { buildElement } from '../dom/buildElement'
import type { CaretReport, DocumentIndentation } from './codeEditorEngine'
import type { OpenDocument } from './editorWorkspace'
import { languageLabelOf } from './languageName'

/** The status bar's EOL names; a one-line file (`none`) shows none. */
const LINE_ENDING_LABEL: Readonly<Record<LineEnding, string | null>> = { lf: 'LF', crlf: 'CRLF', mixed: 'Mixed', none: null }
const SAVE_HINT: string = '⌘S save'
const READ_ONLY_HINT: string = 'Read-only'

/**
 * The status bar under the editor (114.b.E, design §4): `Ln 44, Col 3` · `Spaces: 2` · `UTF-8` · `LF` · `TypeScript`
 * and, on the right, `{node} · ⌘S save` (or `Read-only`).
 *
 * WHAT: Draws the active document's facts. The caret and indentation come from the engine's caret report, kept here
 * until the next one; a report for another document is not drawn. Hidden while no file is open.
 * WHO: `EditorPanel` tells it about caret moves ({@link caretMoved}) and redraws it with the panel ({@link render}).
 * WHEN: For the panel's lifetime.
 */
export class EditorStatusBar {
  readonly element: HTMLElement = buildElement({ tagName: 'footer', className: 'editor-status-bar', attributes: { 'aria-label': 'File status' } })
  /** The engine's last report; null before the first. */
  private caret: CaretReport | null = null

  constructor() {
    this.element.hidden = true
  }

  /** Keeps the engine's latest caret report for the next {@link render}. */
  caretMoved({ caret }: { readonly caret: CaretReport }): void {
    this.caret = caret
  }

  /** Draws the facts of the active document, or hides the bar without one. */
  render({ document, nodeLabel }: { readonly document: OpenDocument | null; readonly nodeLabel: string }): void {
    this.element.hidden = document === null
    if (document === null) {
      this.element.replaceChildren()
      return
    }
    const caret: CaretReport | null = this.caret?.documentId === document.documentId ? this.caret : null
    const items: readonly (string | null)[] = [
      caret === null ? null : `Ln ${caret.line}, Col ${caret.column}`,
      caret === null ? null : indentationLabelOf({ indentation: caret.indentation }),
      encodingLabelOf({ readOnlyReason: document.readOnlyReason }),
      document.lineEnding === undefined ? null : LINE_ENDING_LABEL[document.lineEnding],
      languageLabelOf({ path: document.path })
    ]
    this.element.replaceChildren(
      ...items.filter((item: string | null): item is string => item !== null).map((item: string) => buildItem({ text: item })),
      buildItem({ text: `${nodeLabel} · ${document.isEditable ? SAVE_HINT : READ_ONLY_HINT}`, isTrailing: true })
    )
  }
}

function buildItem({ text, isTrailing = false }: { readonly text: string; readonly isTrailing?: boolean }): HTMLElement {
  return buildElement({ tagName: 'span', className: `editor-status-bar__item${isTrailing ? ' editor-status-bar__item--trailing' : ''}`, text })
}

/** `Spaces: 2` or `Tab Size: 4`, as VS Code names them. */
function indentationLabelOf({ indentation }: { readonly indentation: DocumentIndentation }): string {
  return indentation.usesTabs ? `Tab Size: ${indentation.size}` : `Spaces: ${indentation.size}`
}

/** The editor decodes text as UTF-8 only; a binary or undecodable file says so instead. */
function encodingLabelOf({ readOnlyReason }: { readonly readOnlyReason: ReadOnlyReason | null }): string {
  if (readOnlyReason === 'binary') return 'Binary'
  if (readOnlyReason === 'not_utf8') return 'Not UTF-8'
  return 'UTF-8'
}
