import type { CodeHighlighter } from '../markdown/highlighter/types'
import { markdownCodeHighlighter } from '../markdown/renderMarkdown'
import type { ToolChatRow } from './chatTranscript'
import { errorSection } from './sections/errorSection'
import { createFileChangeDiffSection } from './sections/fileChangeDiffSection'
import { outputSection } from './sections/outputSection'

/**
 * The tool-row seam (114 §3.5). A tool row's body is an ordered list of sections, each owned by its own module
 * (`chat/sections/*`), so later slices add a section (a diff, a spawn chip) without editing `ChatView`.
 * A section that throws is left out and reported; the other sections still show.
 */

/** One part of a tool row's body. */
export interface ToolRowSection {
  /** Unique within one `ToolRowSections`; used in the failure report. */
  readonly name: string
  /** Position in the body, lower first. Today: fileChangeDiff 50, output 100, error 200. */
  readonly order: number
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

  /** Build a row's body from every section, in order. */
  buildBody({ row }: { readonly row: ToolChatRow }): readonly Node[] {
    return this.sections.flatMap((section: ToolRowSection): readonly Node[] => buildSectionReportingFailure({ section, row }))
  }
}

export interface CreateChatToolRowSectionsOptions {
  /** Colours file-change diffs. Defaults to the window's shared highlighter. */
  readonly highlighter?: CodeHighlighter
}

/**
 * Build the chat's tool-row sections.
 *
 * @returns {ToolRowSections} Today's sections: the file-change diff, the plain output, then the error message.
 */
export function createChatToolRowSections({ highlighter = markdownCodeHighlighter }: CreateChatToolRowSectionsOptions = {}): ToolRowSections {
  const sections: ToolRowSections = new ToolRowSections()
  for (const section of [createFileChangeDiffSection({ highlighter }), outputSection, errorSection]) sections.register({ section })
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
