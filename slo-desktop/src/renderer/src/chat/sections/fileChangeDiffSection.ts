import { buildElement } from '../../dom/buildElement'
import { renderDiffCardHtml } from '../../markdown/diff/diffCardController'
import { diffFromToolChange } from '../../markdown/diff/diffFromToolChange'
import type { CodeHighlighter } from '../../markdown/highlighter/types'
import type { ToolChatRow } from '../chatTranscript'
import type { ToolRowSection } from '../toolRowSections'

/**
 * The diff of an `edit` or `write` call in its tool row (114 §4.6), drawn by the shared diff renderer and folded after
 * 40 lines. A failed call still shows what the agent tried, under a "Not applied" label; the tool's own error text
 * follows in the output and error sections.
 */

/** The helper cuts tool input previews at this many characters (`TOOL_INPUT_PREVIEW_MAX_CHARS` in the helper). */
const TOOL_INPUT_PREVIEW_MAX_CHARS: number = 2_000
const FILE_CHANGE_TOOL_NAMES: ReadonlySet<string> = new Set<string>(['edit', 'write'])
const NOT_APPLIED_TEXT: string = 'Not applied'
const TOO_LARGE_TEXT: string = 'Change too large to show here.'

/** Before the output (100) and the error (200), so the row reads: diff, then what the tool said. */
export const FILE_CHANGE_DIFF_SECTION_ORDER: number = 50

/**
 * Build the section for one chat.
 *
 * @param {CodeHighlighter} options.highlighter - Colours the diff; the chat's shared highlighter.
 * @returns {ToolRowSection} The `fileChangeDiff` section.
 */
export function createFileChangeDiffSection({ highlighter }: { readonly highlighter: CodeHighlighter }): ToolRowSection {
  return {
    name: 'fileChangeDiff',
    order: FILE_CHANGE_DIFF_SECTION_ORDER,
    build: ({ row }: { readonly row: ToolChatRow }): readonly Node[] =>
      row.fileChange === null ? missingChangeNodes({ row }) : changeNodes({ row, highlighter })
  }
}

function changeNodes({ row, highlighter }: { readonly row: ToolChatRow; readonly highlighter: CodeHighlighter }): Node[] {
  const fileChange = row.fileChange
  if (fileChange === null) return []
  const template: HTMLTemplateElement = document.createElement('template')
  // Safe: renderDiffCardHtml returns sanitized HTML whose text is escaped.
  template.innerHTML = renderDiffCardHtml({
    input: `tool\n${JSON.stringify(fileChange)}`,
    buildDocument: () => diffFromToolChange({ change: fileChange }),
    highlighter
  })
  const label: Node[] = row.state === 'failed' ? [buildElement({ tagName: 'p', className: 'tool__note tool__note--failed', text: NOT_APPLIED_TEXT })] : []
  return [...label, ...template.content.childNodes]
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
