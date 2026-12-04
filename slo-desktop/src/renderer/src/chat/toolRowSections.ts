import type { CodeHighlighter } from '../markdown/highlighter/types'
import { markdownCodeHighlighter } from '../markdown/renderMarkdown'
import type { ToolChatRow } from './chatTranscript'
import { chatEditContexts, type EditContextBook } from './editContextBook'
import { errorSection } from './sections/errorSection'
import { createFileChangeDiffSection } from './sections/fileChangeDiffSection'
import { createOpenFileSection } from './sections/openFileSection'
import { outputSection } from './sections/outputSection'

/**
 * The tool-row seam (114 §3.5). A tool row's body is an ordered list of sections, each owned by its own module
 * (`chat/sections/*`), so later slices add a section (a diff, a spawn chip) without editing `ChatView`.
 * A section that throws is left out and reported; the other sections still show.
 */

/** Where a section's nodes go in a tool row. */
export type ToolRowSectionPlacement = 'header' | 'body'

/** One part of a tool row. */
export interface ToolRowSection {
  /** Unique within one `ToolRowSections`; used in the failure report. */
  readonly name: string
  /** Position in its place, lower first. Body today: fileChangeDiff 50, output 100, error 200. Header: openFile 10, spawnChips 50. */
  readonly order: number
  /** 114.a.6: `header` puts the nodes in the row's summary line (after its state), `body` (the default) under it. */
  readonly placement?: ToolRowSectionPlacement
  /** The nodes this section adds for a row. Empty when it has nothing to show. */
  build(input: { readonly row: ToolChatRow }): readonly Node[]
}

export class ToolRowSections {
  private sections: readonly ToolRowSection[] = []

  /**
   * Add one section.
   *
   * @throws {Error} When a section with the same name is already registered.
   */
  register({ section }: { readonly section: ToolRowSection }): void {
    if (this.sections.some((existing: ToolRowSection): boolean => existing.name === section.name)) {
      throw new Error(`Tool row section already registered: ${section.name}`)
    }
    this.sections = [...this.sections, section].sort((left: ToolRowSection, right: ToolRowSection): number => left.order - right.order)
  }

  /** Build a row's body from every body section, in order. */
  buildBody({ row }: { readonly row: ToolChatRow }): readonly Node[] {
    return this.buildPlaced({ row, placement: 'body' })
  }

  /** 114.a.6: the extra nodes of a row's summary line (its Open button), in order. */
  buildHeader({ row }: { readonly row: ToolChatRow }): readonly Node[] {
    return this.buildPlaced({ row, placement: 'header' })
  }

  private buildPlaced({ row, placement }: { readonly row: ToolChatRow; readonly placement: ToolRowSectionPlacement }): readonly Node[] {
    return this.sections
      .filter((section: ToolRowSection): boolean => (section.placement ?? 'body') === placement)
      .flatMap((section: ToolRowSection): readonly Node[] => buildSectionReportingFailure({ section, row }))
  }
}

export interface CreateChatToolRowSectionsOptions {
  /** Colours file-change diffs. Defaults to the window's shared highlighter. */
  readonly highlighter?: CodeHighlighter
  /** 114.a.6: the viewed session's worktree, read at every render; Open buttons show only for paths likely inside it. */
  readonly worktreePathOf?: () => string | null
  /** 114.a.6: edit-row contexts. Defaults to the window's book. */
  readonly editContexts?: EditContextBook
}

/**
 * Build the chat's tool-row sections.
 *
 * @returns {ToolRowSections} Today's sections: the Open button in the header (114.a.6), then the file-change diff, the
 * plain output and the error message in the body.
 */
export function createChatToolRowSections({
  highlighter = markdownCodeHighlighter,
  worktreePathOf = (): null => null,
  editContexts = chatEditContexts
}: CreateChatToolRowSectionsOptions = {}): ToolRowSections {
  const sections: ToolRowSections = new ToolRowSections()
  for (const section of [
    createOpenFileSection({ worktreePathOf }),
    createFileChangeDiffSection({ highlighter, worktreePathOf, editContexts }),
    outputSection,
    errorSection
  ]) {
    sections.register({ section })
  }
  return sections
}

function buildSectionReportingFailure({ section, row }: { readonly section: ToolRowSection; readonly row: ToolChatRow }): readonly Node[] {
  try {
    return section.build({ row })
  } catch {
    console.error('[slo-desktop] tool row section failed', { section: section.name })
    return []
  }
}
