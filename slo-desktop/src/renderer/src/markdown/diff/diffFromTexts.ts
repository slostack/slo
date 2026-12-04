import { diffArrays, type ArrayChange } from 'diff'
import { splitSourceLines } from '../highlighter/codeHighlighter'
import { MAX_DIFF_LINES, languageNameOf, type DiffDocument, type DiffFile, type DiffHunk, type DiffLine, type DiffOrigin, type DiffTruncation, type FoldedRegion } from './diffDocument'

/**
 * Two whole texts as a `DiffDocument` (114 §4.2, §4.4). Because both texts are known, the unchanged runs between
 * hunks are folded (3 lines of context each side) and can be expanded from `fullText`. Line endings are compared
 * without carriage returns; a change in line endings only is a note, not a diff of every line.
 */

export interface DiffFromTextsOptions {
  /** The file the texts belong to; names the header and the language. */
  readonly path: string
  /** Null when the old content is unknown, as for a `write`: every line is then added. */
  readonly oldText: string | null
  readonly newText: string
  /** Defaults to `texts`; `diffFromToolChange` passes `tool_write`. */
  readonly origin?: DiffOrigin
}

/** Unchanged lines kept on each side of a change, as `git diff` does. */
export const CONTEXT_LINES: number = 3

const CARRIAGE_RETURN_BEFORE_BREAK: RegExp = /\r\n/g

/**
 * Diff two texts line by line.
 *
 * @returns {DiffDocument} One file, cut at {@link MAX_DIFF_LINES} diff lines.
 */
export function diffFromTexts({ path, oldText, newText, origin = 'texts' }: DiffFromTextsOptions): DiffDocument {
  const oldNormalised: string | null = oldText === null ? null : oldText.replace(CARRIAGE_RETURN_BEFORE_BREAK, '\n')
  const newNormalised: string = newText.replace(CARRIAGE_RETURN_BEFORE_BREAK, '\n')
  const allLines: DiffLine[] = numberedLinesOf({ oldText: oldNormalised, newText: newNormalised })
  const shownLines: DiffLine[] = allLines.slice(0, MAX_DIFF_LINES)
  const isLineEndingOnly: boolean = oldText !== null && oldText !== newText && oldNormalised === newNormalised
  const file: DiffFile = {
    path,
    oldPath: oldText === null ? null : path,
    status: oldText === null ? 'added' : 'modified',
    languageName: languageNameOf({ path, fallbackName: null }),
    ...hunksAndFoldsOf({ lines: shownLines, isWholeTextShown: oldText === null }),
    addedCount: allLines.filter((line: DiffLine): boolean => line.kind === 'add').length,
    removedCount: allLines.filter((line: DiffLine): boolean => line.kind === 'del').length,
    fullText: { oldText: oldNormalised, newText: newNormalised },
    lineEndingNote: isLineEndingOnly ? 'line_endings_changed' : null
  }
  const truncation: DiffTruncation | null =
    shownLines.length < allLines.length ? { shownLines: shownLines.length, totalLines: allLines.length, reason: 'lines' } : null
  return { files: [file], truncation, origin, sourceText: null }
}

/** Every line of both texts, in diff order, numbered on the sides that have it. */
function numberedLinesOf({ oldText, newText }: { readonly oldText: string | null; readonly newText: string }): DiffLine[] {
  const oldLines: string[] = oldText === null || oldText === '' ? [] : splitSourceLines({ code: oldText })
  const newLines: string[] = newText === '' ? [] : splitSourceLines({ code: newText })
  const lines: DiffLine[] = []
  let oldNumber: number = 1
  let newNumber: number = 1
  for (const change of diffArrays(oldLines, newLines) as ArrayChange<string>[]) {
    for (const text of change.value) {
      if (change.added === true) lines.push({ kind: 'add', oldNumber: null, newNumber: newNumber++, text })
      else if (change.removed === true) lines.push({ kind: 'del', oldNumber: oldNumber++, newNumber: null, text })
      else lines.push({ kind: 'ctx', oldNumber: oldNumber++, newNumber: newNumber++, text })
    }
  }
  return lines
}

interface HunksAndFolds {
  readonly hunks: readonly DiffHunk[]
  readonly foldedAfter: FoldedRegion | null
}

/**
 * Cut the lines into hunks: each change keeps {@link CONTEXT_LINES} unchanged lines around it, nearby changes share
 * a hunk, and every other unchanged run becomes a folded region. A write (no old text) is one hunk of every line.
 */
function hunksAndFoldsOf({ lines, isWholeTextShown }: { readonly lines: readonly DiffLine[]; readonly isWholeTextShown: boolean }): HunksAndFolds {
  if (lines.length === 0) return { hunks: [], foldedAfter: null }
  if (isWholeTextShown) return { hunks: [{ heading: null, lines, foldedBefore: null }], foldedAfter: null }
  const shown: boolean[] = shownLineFlags({ lines })
  const hunks: DiffHunk[] = []
  let foldedRun: FoldedRegion | null = null
  for (let runStart: number = 0; runStart < lines.length; runStart = endOfRun({ flags: shown, start: runStart })) {
    const runEnd: number = endOfRun({ flags: shown, start: runStart })
    if (!shown[runStart]) {
      foldedRun = foldOf({ lines, start: runStart, end: runEnd })
      continue
    }
    hunks.push({ heading: null, lines: lines.slice(runStart, runEnd), foldedBefore: foldedRun })
    foldedRun = null
  }
  return { hunks, foldedAfter: foldedRun }
}

/** True for each line inside a hunk: a change, or an unchanged line within the context of one. */
function shownLineFlags({ lines }: { readonly lines: readonly DiffLine[] }): boolean[] {
  const shown: boolean[] = lines.map((): boolean => false)
  lines.forEach((line: DiffLine, index: number): void => {
    if (line.kind === 'ctx') return
    const first: number = Math.max(0, index - CONTEXT_LINES)
    const last: number = Math.min(lines.length - 1, index + CONTEXT_LINES)
    for (let position: number = first; position <= last; position += 1) shown[position] = true
  })
  return shown
}

/** The index after the run of equal flags that starts at `start`. */
function endOfRun({ flags, start }: { readonly flags: readonly boolean[]; readonly start: number }): number {
  let end: number = start
  while (end < flags.length && flags[end] === flags[start]) end += 1
  return end
}

function foldOf({ lines, start, end }: { readonly lines: readonly DiffLine[]; readonly start: number; readonly end: number }): FoldedRegion {
  return { firstOldLine: lines[start].oldNumber ?? 0, firstNewLine: lines[start].newNumber ?? 0, lineCount: end - start }
}
