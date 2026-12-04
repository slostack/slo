import { diffWordsWithSpace, type ChangeObject } from 'diff'
import type { CodeHighlighter, HighlightedLines, HighlightedToken, HighlightOutcome, HighlightRequest } from '../highlighter/types'
import type { DiffDocument, DiffFile, DiffHunk, DiffLine } from './diffDocument'

/**
 * Diff colouring (114 §4.3): asks the shared highlighter for whole blocks, splits them into lines and maps each line
 * back to its diff line, so a construct that spans lines (a block comment, a template string) keeps its colour.
 *
 * | Source                     | Blocks                                                   |
 * |----------------------------|----------------------------------------------------------|
 * | full text known (write, texts) | the whole old text and the whole new text            |
 * | edit fragments, unified hunks  | per hunk: old side (context + removed), new side (context + added) |
 *
 * Pure and synchronous: it reads with `highlightNow` and returns the blocks it is missing; the caller queues them.
 * Word marks (changed words of a paired removed/added line) are character ranges the renderer lays over the tokens.
 */

/** A run of characters of one line, `end` exclusive. */
export interface MarkRange {
  readonly start: number
  readonly end: number
}

/** One diff line ready to draw: tokens whose texts join to the line, and the word marks over them. */
export interface ColouredLine {
  readonly tokens: readonly HighlightedToken[]
  readonly marks: readonly MarkRange[]
}

export interface DiffColouring {
  /** The tokens and marks of one line of the file. A line without colours is one plain token. */
  lineOf(input: { readonly line: DiffLine }): ColouredLine
  /** Blocks whose colours are not cached yet. Each needs one `highlight` call; until then their lines are plain. */
  readonly pendingRequests: readonly HighlightRequest[]
  /** How many blocks this file read from the highlighter. */
  readonly blockCount: number
  /**
   * An unchanged line of the new text that no hunk shows (an expanded fold), coloured from the whole new text.
   *
   * @param {number} input.newNumber - 1-based line number in the new text.
   */
  unchangedLineOf(input: { readonly newNumber: number; readonly text: string }): ColouredLine
}

export interface ColourDiffFileOptions {
  readonly file: DiffFile
  readonly highlighter: CodeHighlighter
  /** Most blocks this file may read; later hunks stay plain. Defaults to {@link MAX_COLOUR_BLOCKS_PER_DOCUMENT}. */
  readonly blockBudget?: number
}

/**
 * Most blocks one diff asks for. The highlight cache holds 400 entries; a diff that needed more than it could keep
 * would evict its own blocks and never finish colouring, so hunks past this budget stay plain.
 */
export const MAX_COLOUR_BLOCKS_PER_DOCUMENT: number = 120

/**
 * Colour every file of a document within one shared block budget.
 *
 * @returns {DiffColouring[]} One colouring per file, in file order.
 */
export function colourDiffDocument({ document, highlighter }: { readonly document: DiffDocument; readonly highlighter: CodeHighlighter }): DiffColouring[] {
  let blockBudget: number = MAX_COLOUR_BLOCKS_PER_DOCUMENT
  return document.files.map((file: DiffFile): DiffColouring => {
    const colouring: DiffColouring = colourDiffFile({ file, highlighter, blockBudget })
    blockBudget = Math.max(0, blockBudget - colouring.blockCount)
    return colouring
  })
}

/** Word marks compare every word with every other; very long (minified) lines are left unmarked. */
const WORD_DIFF_MAX_CHARS: number = 2_000

/**
 * Colour one file of a diff.
 *
 * @returns {DiffColouring} Line lookups, plus the blocks still to highlight.
 */
export function colourDiffFile({ file, highlighter, blockBudget = MAX_COLOUR_BLOCKS_PER_DOCUMENT }: ColourDiffFileOptions): DiffColouring {
  const tokensByLine: Map<DiffLine, readonly HighlightedToken[]> = new Map<DiffLine, readonly HighlightedToken[]>()
  const pendingRequests: HighlightRequest[] = []
  const isColourable: boolean = file.languageName !== null && highlighter.resolveLanguage({ languageName: file.languageName }) !== null
  const blocks: ColourBlock[] = isColourable ? blocksOf({ file }).slice(0, blockBudget) : []
  for (const block of blocks) readBlock({ block, languageName: file.languageName, highlighter, tokensByLine, pendingRequests })
  const marksByLine: Map<DiffLine, readonly MarkRange[]> = wordMarksOf({ file })
  const newTextLines: HighlightedLines = isColourable && file.fullText !== null ? cachedLinesOf({ code: file.fullText.newText, languageName: file.languageName, highlighter }) : []
  return {
    pendingRequests,
    blockCount: blocks.length,
    unchangedLineOf: ({ newNumber, text }: { readonly newNumber: number; readonly text: string }): ColouredLine => ({
      tokens: tokensSpelling({ tokens: newTextLines[newNumber - 1], text }) ?? [{ text, className: null }],
      marks: []
    }),
    lineOf: ({ line }: { readonly line: DiffLine }): ColouredLine => ({
      tokens: tokensByLine.get(line) ?? [{ text: line.text, className: null }],
      marks: marksByLine.get(line) ?? []
    })
  }
}

/** One text to tokenise, and which diff line each of its lines is (null for a line no diff line shows). */
interface ColourBlock {
  readonly code: string
  readonly diffLines: readonly (DiffLine | null)[]
}

function blocksOf({ file }: { readonly file: DiffFile }): ColourBlock[] {
  return file.fullText === null ? file.hunks.flatMap(hunkBlocksOf) : wholeTextBlocksOf({ file })
}

/** The old side and the new side of one hunk. Context lines are read from the new side. */
function hunkBlocksOf(hunk: DiffHunk): ColourBlock[] {
  const oldSide: DiffLine[] = hunk.lines.filter((line: DiffLine): boolean => line.kind === 'ctx' || line.kind === 'del')
  const newSide: DiffLine[] = hunk.lines.filter((line: DiffLine): boolean => line.kind === 'ctx' || line.kind === 'add')
  return [
    sideBlockOf({ lines: oldSide, mapsLine: (line: DiffLine): boolean => line.kind === 'del' }),
    sideBlockOf({ lines: newSide, mapsLine: (): boolean => true })
  ].filter((block: ColourBlock): boolean => block.diffLines.some((line: DiffLine | null): boolean => line !== null))
}

function sideBlockOf({ lines, mapsLine }: { readonly lines: readonly DiffLine[]; readonly mapsLine: (line: DiffLine) => boolean }): ColourBlock {
  return {
    code: lines.map((line: DiffLine): string => line.text).join('\n'),
    diffLines: lines.map((line: DiffLine): DiffLine | null => (mapsLine(line) ? line : null))
  }
}

/** The whole old text colours removed lines; the whole new text colours added and context lines. */
function wholeTextBlocksOf({ file }: { readonly file: DiffFile }): ColourBlock[] {
  if (file.fullText === null) return []
  const lines: DiffLine[] = file.hunks.flatMap((hunk: DiffHunk): DiffLine[] => [...hunk.lines])
  const blocks: ColourBlock[] = [
    numberedBlockOf({ code: file.fullText.newText, lines: lines.filter((line: DiffLine): boolean => line.kind === 'add' || line.kind === 'ctx'), numberOf: (line: DiffLine) => line.newNumber })
  ]
  if (file.fullText.oldText !== null) {
    blocks.push(
      numberedBlockOf({ code: file.fullText.oldText, lines: lines.filter((line: DiffLine): boolean => line.kind === 'del'), numberOf: (line: DiffLine) => line.oldNumber })
    )
  }
  return blocks.filter((block: ColourBlock): boolean => block.code !== '')
}

/** A block of a whole text: the diff line shown at each 1-based line number of that text. */
function numberedBlockOf({
  code,
  lines,
  numberOf
}: {
  readonly code: string
  readonly lines: readonly DiffLine[]
  readonly numberOf: (line: DiffLine) => number | null
}): ColourBlock {
  const diffLines: (DiffLine | null)[] = []
  for (const line of lines) {
    const lineNumber: number | null = numberOf(line)
    if (lineNumber !== null) diffLines[lineNumber - 1] = line
  }
  return { code, diffLines: Array.from(diffLines, (line: DiffLine | null | undefined): DiffLine | null => line ?? null) }
}

function readBlock({
  block,
  languageName,
  highlighter,
  tokensByLine,
  pendingRequests
}: {
  readonly block: ColourBlock
  readonly languageName: string | null
  readonly highlighter: CodeHighlighter
  readonly tokensByLine: Map<DiffLine, readonly HighlightedToken[]>
  readonly pendingRequests: HighlightRequest[]
}): void {
  const request: HighlightRequest = { code: block.code, languageName }
  const outcome: HighlightOutcome | null = highlighter.highlightNow(request)
  if (outcome === null) pendingRequests.push(request)
  if (outcome?.kind !== 'highlighted') return
  mapBlockLines({ block, lines: outcome.lines, tokensByLine })
}

/** The lines of a cached block, or none. */
function cachedLinesOf({ code, languageName, highlighter }: { readonly code: string; readonly languageName: string | null; readonly highlighter: CodeHighlighter }): HighlightedLines {
  const outcome: HighlightOutcome | null = highlighter.highlightNow({ code, languageName })
  return outcome?.kind === 'highlighted' ? outcome.lines : []
}

/** The tokens when they spell exactly the text, else null: a stale or partial block never shows other text. */
function tokensSpelling({ tokens, text }: { readonly tokens: readonly HighlightedToken[] | undefined; readonly text: string }): readonly HighlightedToken[] | null {
  if (tokens === undefined) return null
  return tokens.map((token: HighlightedToken): string => token.text).join('') === text ? tokens : null
}

/** Gives each diff line the tokens of its block line, when they spell the same text (a partial outcome stops early). */
function mapBlockLines({
  block,
  lines,
  tokensByLine
}: {
  readonly block: ColourBlock
  readonly lines: HighlightedLines
  readonly tokensByLine: Map<DiffLine, readonly HighlightedToken[]>
}): void {
  block.diffLines.forEach((line: DiffLine | null, index: number): void => {
    const tokens: readonly HighlightedToken[] | null = line === null ? null : tokensSpelling({ tokens: lines[index], text: line.text })
    if (line !== null && tokens !== null) tokensByLine.set(line, tokens)
  })
}

/**
 * Pairs the first removed line of a change with its first added line, the second with the second, and so on, as
 * 113.a.2.10 did. Each pair gets marks where the words differ; lines past the shorter run get none.
 */
function wordMarksOf({ file }: { readonly file: DiffFile }): Map<DiffLine, readonly MarkRange[]> {
  const marksByLine: Map<DiffLine, readonly MarkRange[]> = new Map<DiffLine, readonly MarkRange[]>()
  for (const change of file.hunks.flatMap((hunk: DiffHunk): ChangeRun[] => changeRunsOf({ lines: hunk.lines }))) {
    const pairCount: number = Math.min(change.removed.length, change.added.length)
    for (let index: number = 0; index < pairCount; index += 1) {
      markPair({ removed: change.removed[index], added: change.added[index], marksByLine })
    }
  }
  return marksByLine
}

/** A run of removed and added lines with no context line between them. */
interface ChangeRun {
  readonly removed: DiffLine[]
  readonly added: DiffLine[]
}

function changeRunsOf({ lines }: { readonly lines: readonly DiffLine[] }): ChangeRun[] {
  const runs: ChangeRun[] = []
  let current: ChangeRun | null = null
  for (const line of lines) {
    if (line.kind !== 'add' && line.kind !== 'del') {
      current = null
      continue
    }
    if (current === null) {
      current = { removed: [], added: [] }
      runs.push(current)
    }
    if (line.kind === 'add') current.added.push(line)
    else current.removed.push(line)
  }
  return runs
}

function markPair({
  removed,
  added,
  marksByLine
}: {
  readonly removed: DiffLine
  readonly added: DiffLine
  readonly marksByLine: Map<DiffLine, readonly MarkRange[]>
}): void {
  if (removed.text.length > WORD_DIFF_MAX_CHARS || added.text.length > WORD_DIFF_MAX_CHARS) return
  const changes: ChangeObject<string>[] = diffWordsWithSpace(removed.text, added.text)
  if (!changes.some((change: ChangeObject<string>): boolean => change.added === true || change.removed === true)) return
  marksByLine.set(removed, markRangesOf({ changes, side: 'removed' }))
  marksByLine.set(added, markRangesOf({ changes, side: 'added' }))
}

/** The changed words of one side, as ranges over that side's text. */
function markRangesOf({ changes, side }: { readonly changes: readonly ChangeObject<string>[]; readonly side: 'removed' | 'added' }): MarkRange[] {
  const ranges: MarkRange[] = []
  let offset: number = 0
  for (const change of changes) {
    const isOtherSide: boolean = side === 'removed' ? change.added === true : change.removed === true
    if (isOtherSide) continue
    const isMarked: boolean = side === 'removed' ? change.removed === true : change.added === true
    if (isMarked) ranges.push({ start: offset, end: offset + change.value.length })
    offset += change.value.length
  }
  return ranges
}
