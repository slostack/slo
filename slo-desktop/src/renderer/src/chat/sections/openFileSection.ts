import { buildElement } from '../../dom/buildElement'
import { isPathLikelyInside } from '../../editor/isPathLikelyInside'
import type { ToolChatRow } from '../chatTranscript'
import type { ToolRowSection } from '../toolRowSections'

/**
 * "Open" in the header of an `edit`, `write` or `read` row (114.a.6 §6.7): opens the file the tool touched in the
 * editor. The path is the structured change's (`toolFileChange.path`), else the `path` of the input preview (a `read`,
 * or an older helper's edit). It shows only when the path likely lies inside the viewed worktree; the helper decides.
 */

const FILE_TOOL_NAMES: ReadonlySet<string> = new Set<string>(['edit', 'write', 'read'])
/** The `path` value of a JSON preview cut at the helper's limit, where `JSON.parse` fails. */
const PREVIEW_PATH_PATTERN: RegExp = /"path"\s*:\s*("(?:[^"\\]|\\.)*")/

/** First in the summary's extra nodes. */
export const OPEN_FILE_SECTION_ORDER: number = 10

/**
 * Build the section for one chat.
 *
 * @param {() => string | null} options.worktreePathOf - The viewed session's worktree, read at every render.
 * @returns {ToolRowSection} The `openFile` header section.
 */
export function createOpenFileSection({ worktreePathOf }: { readonly worktreePathOf: () => string | null }): ToolRowSection {
  return {
    name: 'openFile',
    order: OPEN_FILE_SECTION_ORDER,
    placement: 'header',
    build: ({ row }: { readonly row: ToolChatRow }): readonly Node[] => {
      const path: string | null = toolPathOf({ row })
      if (path === null || !isPathLikelyInside({ path, workdir: worktreePathOf() })) return []
      return [
        buildElement({
          tagName: 'button',
          className: 'btn btn--ghost tool__open',
          text: 'Open',
          attributes: { type: 'button', 'data-action': 'open-in-editor', 'data-path': path, 'data-mode': 'file', title: `Open ${path} in the editor` }
        })
      ]
    }
  }
}

/** The file a file tool's row names, or null for any other tool or a row without a path. */
function toolPathOf({ row }: { readonly row: ToolChatRow }): string | null {
  if (!FILE_TOOL_NAMES.has(row.toolName)) return null
  return row.fileChange?.path ?? previewPathOf({ preview: row.inputPreview })
}

function previewPathOf({ preview }: { readonly preview: string | null }): string | null {
  const quoted: string | undefined = preview === null ? undefined : PREVIEW_PATH_PATTERN.exec(preview)?.[1]
  if (quoted === undefined) return null
  try {
    const path: unknown = JSON.parse(quoted)
    return typeof path === 'string' && path !== '' ? path : null
  } catch {
    return null
  }
}
