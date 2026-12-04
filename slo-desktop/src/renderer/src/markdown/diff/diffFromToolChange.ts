import { diffArrays, type ArrayChange } from 'diff'
import type { ToolFileChange } from '../../../../shared/contract'
import { splitSourceLines } from '../highlighter/codeHighlighter'
import { MAX_DIFF_LINES, languageNameOf, type DiffDocument, type DiffHunk, type DiffLine, type DiffTruncation } from './diffDocument'
import { diffFromTexts } from './diffFromTexts'

/**
 * The change of an `edit` or `write` tool call as a `DiffDocument` (114 §4.2, §4.7).
 *
 * A `write` is all added lines, numbered from 1: the tool records no old content. An `edit` carries only its
 * fragments, so each pair is one hunk labelled `edit i of n` whose lines have no numbers (slice 6 may locate them).
 */

export interface DiffFromToolChangeOptions {
  readonly change: ToolFileChange
}

/**
 * Build the document of one tool change.
 *
 * @returns {DiffDocument} One file, cut at {@link MAX_DIFF_LINES} diff lines.
 */
export function diffFromToolChange({ change }: DiffFromToolChangeOptions): DiffDocument {
  if (change.operation === 'write') return diffFromTexts({ path: change.path, oldText: null, newText: change.content, origin: 'tool_write' })
  return diffFromEdit({ path: change.path, edits: change.edits })
}

interface EditPair {
  readonly oldText: string
  readonly newText: string
}

function diffFromEdit({ path, edits }: { readonly path: string; readonly edits: readonly EditPair[] }): DiffDocument {
  const allHunks: DiffHunk[] = edits.map(
    (pair: EditPair, index: number): DiffHunk => ({ heading: `edit ${index + 1} of ${edits.length}`, lines: fragmentLinesOf({ pair }), foldedBefore: null })
  )
  const allLines: DiffLine[] = allHunks.flatMap((hunk: DiffHunk): DiffLine[] => [...hunk.lines])
  return {
    files: [
      {
        path,
        oldPath: path,
        status: 'modified',
        languageName: languageNameOf({ path, fallbackName: null }),
        hunks: limitHunks({ hunks: allHunks }),
        addedCount: allLines.filter((line: DiffLine): boolean => line.kind === 'add').length,
        removedCount: allLines.filter((line: DiffLine): boolean => line.kind === 'del').length,
        fullText: null,
        foldedAfter: null,
        lineEndingNote: null
      }
    ],
    truncation: truncationOf({ totalLines: allLines.length }),
    origin: 'tool_edit',
    sourceText: null
  }
}

/** The lines of one pair: what was replaced, with unchanged lines shared by both fragments kept as context. */
function fragmentLinesOf({ pair }: { readonly pair: EditPair }): DiffLine[] {
  const changes: ArrayChange<string>[] = diffArrays(fragmentLines({ text: pair.oldText }), fragmentLines({ text: pair.newText }))
  return changes.flatMap((change: ArrayChange<string>): DiffLine[] =>
    change.value.map((text: string): DiffLine => ({ kind: lineKindOf({ change }), oldNumber: null, newNumber: null, text }))
  )
}

function lineKindOf({ change }: { readonly change: ArrayChange<string> }): DiffLine['kind'] {
  if (change.added === true) return 'add'
  return change.removed === true ? 'del' : 'ctx'
}

/** Fragments are compared without carriage returns; an empty fragment has no lines. */
function fragmentLines({ text }: { readonly text: string }): string[] {
  return text === '' ? [] : splitSourceLines({ code: text.replace(/\r\n/g, '\n') })
}

/** Keep whole hunks, then part of the hunk that crosses {@link MAX_DIFF_LINES}. */
function limitHunks({ hunks }: { readonly hunks: readonly DiffHunk[] }): DiffHunk[] {
  const kept: DiffHunk[] = []
  let budget: number = MAX_DIFF_LINES
  for (const hunk of hunks) {
    if (budget === 0) break
    kept.push(hunk.lines.length <= budget ? hunk : { ...hunk, lines: hunk.lines.slice(0, budget) })
    budget -= Math.min(budget, hunk.lines.length)
  }
  return kept
}

function truncationOf({ totalLines }: { readonly totalLines: number }): DiffTruncation | null {
  return totalLines > MAX_DIFF_LINES ? { shownLines: MAX_DIFF_LINES, totalLines, reason: 'lines' } : null
}
