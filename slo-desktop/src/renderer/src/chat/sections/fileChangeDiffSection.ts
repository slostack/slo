import type { ToolFileChange } from '../../../../shared/contract'
import { buildElement } from '../../dom/buildElement'
import { isPathLikelyInside } from '../../editor/isPathLikelyInside'
import { renderDiffCardHtml } from '../../markdown/diff/diffCardController'
import { diffFromTexts } from '../../markdown/diff/diffFromTexts'
import { diffFromToolChange } from '../../markdown/diff/diffFromToolChange'
import type { CodeHighlighter } from '../../markdown/highlighter/types'
import type { ToolChatRow } from '../chatTranscript'
import type { EditContext, EditContextBook } from '../editContextBook'
import type { ToolRowSection } from '../toolRowSections'

/**
 * The diff of an `edit` or `write` call in its tool row (114 §4.6), drawn by the shared diff renderer and folded after
 * 40 lines. A failed call still shows what the agent tried, under a "Not applied" label; the tool's own error text
 * follows in the output and error sections.
 *
 * 114.a.6: the card's file header offers Open file and Open diff in editor for a path inside the viewed worktree. An
 * applied `edit` row also offers "Show context": once the file has been read and every replacement found in it, the
 * row shows the whole-file diff with real line numbers and unchanged lines; otherwise it says why not.
 */

/** The helper cuts tool input previews at this many characters (`TOOL_INPUT_PREVIEW_MAX_CHARS` in the helper). */
const TOOL_INPUT_PREVIEW_MAX_CHARS: number = 2_000
const FILE_CHANGE_TOOL_NAMES: ReadonlySet<string> = new Set<string>(['edit', 'write'])
const NOT_APPLIED_TEXT: string = 'Not applied'
const TOO_LARGE_TEXT: string = 'Change too large to show here.'
const CONTEXT_UNAVAILABLE_TEXT: string = 'The file has changed since this edit; context is not available.'

/** Before the output (100) and the error (200), so the row reads: diff, then what the tool said. */
export const FILE_CHANGE_DIFF_SECTION_ORDER: number = 50

/**
 * Build the section for one chat.
 *
 * @param {CodeHighlighter} options.highlighter - Colours the diff; the chat's shared highlighter.
 * @param {() => string | null} options.worktreePathOf - 114.a.6: the viewed session's worktree, read at every render.
 * @param {EditContextBook} options.editContexts - 114.a.6: the edit rows' whole-file contexts.
 * @returns {ToolRowSection} The `fileChangeDiff` section.
 */
export function createFileChangeDiffSection({
  highlighter,
  worktreePathOf,
  editContexts
}: {
  readonly highlighter: CodeHighlighter
  readonly worktreePathOf: () => string | null
  readonly editContexts: EditContextBook
}): ToolRowSection {
  return {
    name: 'fileChangeDiff',
    order: FILE_CHANGE_DIFF_SECTION_ORDER,
    build: ({ row }: { readonly row: ToolChatRow }): readonly Node[] =>
      row.fileChange === null ? missingChangeNodes({ row }) : changeNodes({ row, fileChange: row.fileChange, highlighter, worktreePath: worktreePathOf(), editContexts })
  }
}

function changeNodes({
  row,
  fileChange,
  highlighter,
  worktreePath,
  editContexts
}: {
  readonly row: ToolChatRow
  readonly fileChange: ToolFileChange
  readonly highlighter: CodeHighlighter
  readonly worktreePath: string | null
  readonly editContexts: EditContextBook
}): Node[] {
  const canShowContext: boolean =
    fileChange.operation === 'edit' && row.state === 'done' && isPathLikelyInside({ path: fileChange.path, workdir: worktreePath })
  if (canShowContext && fileChange.operation === 'edit') editContexts.track({ key: row.toolCallId, change: fileChange })
  const context: EditContext | null = canShowContext ? editContexts.contextOf({ key: row.toolCallId }) : null
  const template: HTMLTemplateElement = document.createElement('template')
  // Safe: renderDiffCardHtml returns sanitized HTML whose text is escaped.
  template.innerHTML =
    context?.kind === 'located'
      ? renderDiffCardHtml({
          input: `context\n${fileChange.path}\n${context.oldText}\u0000${context.newText}`,
          buildDocument: () => diffFromTexts({ path: fileChange.path, oldText: context.oldText, newText: context.newText, origin: 'tool_edit' }),
          highlighter,
          worktreePath
        })
      : renderDiffCardHtml({
          input: `tool\n${JSON.stringify(fileChange)}`,
          buildDocument: () => diffFromToolChange({ change: fileChange }),
          highlighter,
          worktreePath
        })
  const label: Node[] = row.state === 'failed' ? [buildElement({ tagName: 'p', className: 'tool__note tool__note--failed', text: NOT_APPLIED_TEXT })] : []
  return [...label, ...template.content.childNodes, ...(canShowContext ? contextNodes({ row, context }) : [])]
}

/** Under an edit row's fragment diff: the "Show context" button, or why context is not available. */
function contextNodes({ row, context }: { readonly row: ToolChatRow; readonly context: EditContext | null }): Node[] {
  if (context?.kind === 'located') return []
  if (context?.kind === 'unavailable') return [buildElement({ tagName: 'p', className: 'tool__note', text: CONTEXT_UNAVAILABLE_TEXT })]
  return [
    buildElement({
      tagName: 'button',
      className: 'btn btn--ghost tool__context',
      text: 'Show context',
      attributes: { type: 'button', 'data-action': 'show-edit-context', 'data-edit-key': row.toolCallId }
    })
  ]
}

/**
 * A file change the helper did not send. A preview cut at the helper's limit means the change was too large (or
 * over the page budget), so the row says so; a short preview means an older helper, which keeps today's row.
 */
function missingChangeNodes({ row }: { readonly row: ToolChatRow }): Node[] {
  const isCutPreview: boolean = (row.inputPreview ?? '').length >= TOOL_INPUT_PREVIEW_MAX_CHARS
  if (!FILE_CHANGE_TOOL_NAMES.has(row.toolName) || !isCutPreview) return []
  return [buildElement({ tagName: 'p', className: 'tool__note', text: TOO_LARGE_TEXT })]
}
