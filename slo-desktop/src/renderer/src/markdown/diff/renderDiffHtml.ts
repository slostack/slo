import { isPathLikelyInside } from '../../editor/isPathLikelyInside'
import type { CodeHighlighter, HighlightedToken, HighlightRequest } from '../highlighter/types'
import { colourDiffDocument, type ColouredLine, type DiffColouring, type MarkRange } from './diffColouring'
import { lineCountOf, type DiffDocument, type DiffFile, type DiffHunk, type DiffLine, type DiffTruncation, type FoldedRegion } from './diffDocument'
import { DIFF_LAYOUTS, TOOL_ROW_FOLD_LINES, type DiffLayout, type DiffViewState } from './diffViewState'

/**
 * Diff rendering (114 §4.4): one card's HTML in ONE layout. Only the active layout is in the DOM (113.a.2.10 had both,
 * 2.4 MB for 4,800 lines); switching re-renders that card from its cached document.
 *
 * Pure and synchronous: colours are read with `highlightNow`, and the blocks still missing are returned for the
 * caller to queue. The output uses classes and data attributes only, never `style=`, and every text and attribute
 * value is escaped here. Buttons name their action with `data-action` (`chat/actions/diffActions.ts`); slice 6 adds
 * header buttons through options, not by editing this module.
 */

export interface RenderDiffHtmlOptions {
  readonly document: DiffDocument
  readonly highlighter: CodeHighlighter
  /** The card's choices, its layout included. */
  readonly viewState: DiffViewState
  /** Keys the card and its registry entry: a hash of the whole input. Hex, so it needs no escaping. */
  readonly diffKey: string
  /**
   * 114.a.6: the viewed session's worktree. A file whose path likely lies inside it gets "Open file" and "Open diff
   * in editor" in its header (a deleted file only the diff); null (the default) shows neither.
   */
  readonly worktreePath?: string | null
}

/** One drawn card. */
export interface RenderedDiffCard {
  readonly html: string
  /** Colour blocks not cached yet. Empty when the card is fully coloured. */
  readonly pendingRequests: readonly HighlightRequest[]
}

/** The attribute that carries a card's diff key. */
export const DIFF_KEY_ATTRIBUTE: string = 'data-diff-key'
/** The attribute that names the view a card was drawn in (see `viewKeyOf`). */
export const DIFF_VIEW_ATTRIBUTE: string = 'data-diff-view'
/** Files listed above the sections from this many files on (114 §4.4). */
const FILE_LIST_MIN_FILES: number = 3
const UNNAMED_FILE_LABEL: string = 'Changes'
const MINUS_SIGN: string = '−'
/** The labels of the file header's layout segment (design §3). */
const LAYOUT_BUTTON_LABEL: Record<DiffLayout, string> = { unified: 'Unified', split: 'Split' }

/**
 * A text key of everything that changes a card's HTML apart from its colours (including the worktree the editor
 * buttons were judged against, 114.a.6), so a card drawn for another view can be told apart by one attribute.
 */
export function viewKeyOf({ viewState, worktreePath = null }: { readonly viewState: DiffViewState; readonly worktreePath?: string | null }): string {
  return [
    viewState.layout,
    worktreePath ?? '',
    [...viewState.layoutByFileKey].map(([fileKey, fileLayout]) => `${fileKey}=${fileLayout}`).join(','),
    [...viewState.expandedRegionKeys].join(','),
    [...viewState.collapsedFileKeys].join(','),
    viewState.isFoldedAtLineLimit ? 'folded' : 'all'
  ].join('|')
}

/**
 * Draw one diff card.
 *
 * @returns {RenderedDiffCard} The card HTML and the colour blocks it still waits for.
 */
export function renderDiffHtml({ document, highlighter, viewState, diffKey, worktreePath = null }: RenderDiffHtmlOptions): RenderedDiffCard {
  const colourings: DiffColouring[] = colourDiffDocument({ document, highlighter })
  const pendingRequests: HighlightRequest[] = colourings.flatMap((colouring: DiffColouring) => [...colouring.pendingRequests])
  const totalLines: number = document.files.reduce((count: number, file: DiffFile): number => count + lineCountOf({ file }), 0)
  const isFolded: boolean = viewState.isFoldedAtLineLimit && totalLines > TOOL_ROW_FOLD_LINES
  const cardAttributes: string = [
    `class="codecard codecard--diff"`,
    `${DIFF_KEY_ATTRIBUTE}="${diffKey}"`,
    `${DIFF_VIEW_ATTRIBUTE}="${escapeHtml(viewKeyOf({ viewState, worktreePath }))}"`,
    pendingRequests.length > 0 ? 'data-highlight="pending"' : '',
    isFolded ? 'data-collapsed="on"' : ''
  ].filter((attribute: string): boolean => attribute !== '').join(' ')
  const html: string = [
    `<figure ${cardAttributes}>`,
    copyAllBarHtml({ document }),
    document.files.length >= FILE_LIST_MIN_FILES ? fileListHtml({ files: document.files }) : '',
    ...document.files.map((file: DiffFile, fileIndex: number): string =>
      fileSectionHtml({ document, file, fileIndex, colouring: colourings[fileIndex], viewState, worktreePath })
    ),
    document.files.length === 0 && document.truncation !== null ? `<p class="diff-notice">${escapeHtml(truncationText({ document }))}</p>` : '',
    isFolded ? `<button class="codecard__more" type="button" data-action="expand-diff">Show all ${totalLines} lines</button>` : '',
    '</figure>',
    ''
  ].join('')
  return { html, pendingRequests }
}

/** The top bar with "Copy all", for a card of two or more files. One file carries Copy in its own header (design §3). */
function copyAllBarHtml({ document }: { readonly document: DiffDocument }): string {
  if (document.files.length === 1) return ''
  return '<figcaption class="codecard__bar"><span class="lang">diff</span><button class="btn btn--ghost" type="button" data-action="copy-diff">Copy all</button></figcaption>'
}

function fileListHtml({ files }: { readonly files: readonly DiffFile[] }): string {
  const items: string = files
    .map((file: DiffFile): string => `<li><span class="diff-filelist__path">${escapeHtml(file.path ?? UNNAMED_FILE_LABEL)}</span>${statsHtml({ file })}</li>`)
    .join('')
  return `<ul class="diff-filelist">${items}</ul>`
}

function statsHtml({ file }: { readonly file: DiffFile }): string {
  return [
    '<span class="diff-file__stats">',
    `<span class="diff-stat diff-stat--add">+${file.addedCount}</span>`,
    `<span class="diff-stat diff-stat--del">${MINUS_SIGN}${file.removedCount}</span>`,
    '</span>'
  ].join('')
}

interface FileSectionInput {
  readonly document: DiffDocument
  readonly file: DiffFile
  readonly fileIndex: number
  readonly colouring: DiffColouring
  readonly viewState: DiffViewState
  readonly worktreePath: string | null
}

function fileSectionHtml(input: FileSectionInput): string {
  const { file, fileIndex, viewState } = input
  const fileKey: string = String(fileIndex)
  const fileLayout: DiffLayout = viewState.layoutByFileKey.get(fileKey) ?? viewState.layout
  const isCollapsed: boolean = viewState.collapsedFileKeys.has(fileKey)
  return [
    `<section class="diff-file" data-layout="${fileLayout}" data-file-index="${fileIndex}"${isCollapsed ? ' data-collapsed="on"' : ''}>`,
    '<header class="diff-file__head">',
    `<button class="btn btn--ghost diff-file__fold" type="button" data-action="toggle-file" aria-expanded="${!isCollapsed}" aria-label="Show or hide this file">${isCollapsed ? '▸' : '▾'}</button>`,
    `<span class="diff-file__path">${escapeHtml(file.path ?? UNNAMED_FILE_LABEL)}</span>`,
    statsHtml({ file }),
    layoutSegmentHtml({ fileLayout }),
    '<button class="btn btn--ghost diff-file__copy" type="button" data-action="copy-diff">Copy</button>',
    editorButtonsHtml({ file, worktreePath: input.worktreePath }),
    '</header>',
    isCollapsed ? '' : `<div class="diff-scroll"><table class="diff-table"><tbody class="diff-rows diff-rows--${fileLayout}">${fileRowsHtml({ ...input, fileLayout })}</tbody></table></div>`,
    '</section>',
    ''
  ].join('')
}

/** Unified | Split as one segment; the shown layout is pressed, the other switches to itself (114.b.D). */
function layoutSegmentHtml({ fileLayout }: { readonly fileLayout: DiffLayout }): string {
  const buttons: string = DIFF_LAYOUTS.map(
    (layout: DiffLayout): string =>
      `<button class="btn btn--ghost diff-seg__btn" type="button" data-action="diff-layout" data-layout="${layout}" aria-pressed="${layout === fileLayout}">${LAYOUT_BUTTON_LABEL[layout]}</button>`
  ).join('')
  return `<span class="diff-seg" role="group" aria-label="Layout">${buttons}</span>`
}

// 114.a.6
/** The file header's editor buttons: the file (unless the change deleted it) and its HEAD ↔ working tree diff. */
function editorButtonsHtml({ file, worktreePath }: { readonly file: DiffFile; readonly worktreePath: string | null }): string {
  const path: string | null = file.path
  if (path === null || !isPathLikelyInside({ path, workdir: worktreePath })) return ''
  const attributes: string = `type="button" data-action="open-in-editor" data-path="${escapeHtml(path)}"`
  return [
    file.status === 'deleted' ? '' : `<button class="btn btn--ghost diff-file__open" ${attributes} data-mode="file">Open file</button>`,
    `<button class="btn btn--ghost diff-file__open" ${attributes} data-mode="diff">Open diff in editor</button>`
  ].join('')
}

function fileRowsHtml(input: FileSectionInput & { readonly fileLayout: DiffLayout }): string {
  const { document, file, fileIndex } = input
  const rowsOfLines: LinesToRows = ROWS_BY_LAYOUT[input.fileLayout]
  const hunkRows: string = file.hunks
    .map((hunk: DiffHunk, hunkIndex: number): string =>
      [
        foldedRegionHtml({ ...input, region: hunk.foldedBefore, regionKey: `${fileIndex}:${hunkIndex}`, rowsOfLines }),
        hunk.heading === null ? '' : `<tr class="diff-line diff-line--hunk"><td class="diff-hunk" colspan="4">${escapeHtml(hunk.heading)}</td></tr>`,
        rowsOfLines({ lines: hunk.lines, colouring: input.colouring })
      ].join('')
    )
    .join('')
  const isLastFile: boolean = fileIndex === document.files.length - 1
  return [
    fileNoteHtml({ document, file }),
    hunkRows,
    foldedRegionHtml({ ...input, region: file.foldedAfter, regionKey: `${fileIndex}:${file.hunks.length}`, rowsOfLines }),
    isLastFile && document.truncation !== null ? fullWidthRowHtml({ kind: 'truncated', text: truncationText({ document }) }) : ''
  ].join('')
}

/** The one-line note of a file whose change has no lines to show (114 §4.8). */
function fileNoteHtml({ document, file }: { readonly document: DiffDocument; readonly file: DiffFile }): string {
  const note: string | null = fileNoteText({ document, file })
  return note === null ? '' : fullWidthRowHtml({ kind: 'note', text: note })
}

function fileNoteText({ document, file }: { readonly document: DiffDocument; readonly file: DiffFile }): string | null {
  if (file.status === 'binary') return 'Binary file changed'
  if (file.lineEndingNote === 'line_endings_changed') return 'Line endings changed'
  if (file.hunks.length > 0) return null
  if (file.status === 'renamed') return `Renamed ${file.oldPath ?? ''} → ${file.path ?? ''}`
  if (file.status === 'added' && document.origin === 'tool_write') return 'Empty file created'
  return null
}

function truncationText({ document }: { readonly document: DiffDocument }): string {
  const truncation: DiffTruncation | null = document.truncation
  return truncation === null ? '' : `Diff truncated: showing the first ${truncation.shownLines} of ${truncation.totalLines} lines.`
}

/** A folded run: one "Expand" row, or its lines when the user expanded it. Lines come from the full new text. */
function foldedRegionHtml({
  file,
  region,
  regionKey,
  viewState,
  colouring,
  rowsOfLines
}: FileSectionInput & { readonly region: FoldedRegion | null; readonly regionKey: string; readonly rowsOfLines: LinesToRows }): string {
  if (region === null || file.fullText === null) return ''
  if (!viewState.expandedRegionKeys.has(regionKey)) {
    const label: string = `⋯ Expand ${region.lineCount} unchanged line${region.lineCount === 1 ? '' : 's'}`
    return `<tr class="diff-line diff-line--fold"><td colspan="4"><button class="diff-fold" type="button" data-action="expand-region" data-region="${escapeHtml(regionKey)}">${label}</button></td></tr>`
  }
  const newLines: string[] = file.fullText.newText.split('\n')
  const lines: DiffLine[] = Array.from({ length: region.lineCount }, (_: unknown, offset: number): DiffLine => ({
    kind: 'ctx',
    oldNumber: region.firstOldLine + offset,
    newNumber: region.firstNewLine + offset,
    text: newLines[region.firstNewLine - 1 + offset] ?? ''
  }))
  return rowsOfLines({ lines, colouring: { ...colouring, lineOf: ({ line }) => colouring.unchangedLineOf({ newNumber: line.newNumber ?? 0, text: line.text }) } })
}

type LinesToRows = (input: { readonly lines: readonly DiffLine[]; readonly colouring: DiffColouring }) => string

const ROWS_BY_LAYOUT: Record<DiffLayout, LinesToRows> = {
  unified: ({ lines, colouring }) => lines.map((line: DiffLine): string => unifiedRowHtml({ line, coloured: colouring.lineOf({ line }) })).join(''),
  split: ({ lines, colouring }) => splitRowsHtml({ lines, colouring })
}

function unifiedRowHtml({ line, coloured }: { readonly line: DiffLine; readonly coloured: ColouredLine }): string {
  if (line.kind === 'note') return fullWidthRowHtml({ kind: 'note', text: line.text })
  return [
    `<tr class="diff-line diff-line--${line.kind}">`,
    `<td class="diff-num">${line.oldNumber ?? ''}</td>`,
    `<td class="diff-num">${line.newNumber ?? ''}</td>`,
    `<td class="diff-sign">${SIGN_BY_KIND[line.kind]}</td>`,
    `<td class="diff-code">${codeHtmlOf({ coloured, kind: line.kind })}</td>`,
    '</tr>'
  ].join('')
}

const SIGN_BY_KIND: Record<DiffLine['kind'], string> = { add: '+', del: '-', ctx: '', note: '' }

/** A context line sits on both sides; a run of removed and added lines is paired row by row. */
function splitRowsHtml({ lines, colouring }: { readonly lines: readonly DiffLine[]; readonly colouring: DiffColouring }): string {
  const rows: string[] = []
  let removed: DiffLine[] = []
  let added: DiffLine[] = []
  const flushChange = (): void => {
    for (let index: number = 0; index < Math.max(removed.length, added.length); index += 1) {
      rows.push(splitRowHtml({ left: removed[index] ?? null, right: added[index] ?? null, colouring }))
    }
    removed = []
    added = []
  }
  for (const line of lines) {
    if (line.kind === 'del') removed.push(line)
    else if (line.kind === 'add') added.push(line)
    else {
      flushChange()
      rows.push(line.kind === 'note' ? fullWidthRowHtml({ kind: 'note', text: line.text }) : splitRowHtml({ left: line, right: line, colouring }))
    }
  }
  flushChange()
  return rows.join('')
}

function splitRowHtml({ left, right, colouring }: { readonly left: DiffLine | null; readonly right: DiffLine | null; readonly colouring: DiffColouring }): string {
  return [
    '<tr class="diff-line diff-line--split">',
    `<td class="diff-num">${left?.oldNumber ?? ''}</td>`,
    splitCodeCellHtml({ line: left, colouring }),
    `<td class="diff-num">${right?.newNumber ?? ''}</td>`,
    splitCodeCellHtml({ line: right, colouring }),
    '</tr>'
  ].join('')
}

function splitCodeCellHtml({ line, colouring }: { readonly line: DiffLine | null; readonly colouring: DiffColouring }): string {
  if (line === null) return '<td class="diff-code diff-code--empty"></td>'
  return `<td class="diff-code diff-code--${line.kind}">${codeHtmlOf({ coloured: colouring.lineOf({ line }), kind: line.kind })}</td>`
}

/** A row that spans every column: a no-newline note, a file note, or the truncation notice. */
function fullWidthRowHtml({ kind, text }: { readonly kind: 'note' | 'truncated'; readonly text: string }): string {
  return `<tr class="diff-line diff-line--${kind}"><td class="diff-note" colspan="4">${escapeHtml(text)}</td></tr>`
}

const WORD_MARK_CLASS: Record<'add' | 'del', string> = { add: 'diff-word--add', del: 'diff-word--del' }

/**
 * A line's tokens with its word marks laid over them. Tokens are split at mark boundaries (`splitTokensAt`), so a
 * mark wraps the coloured spans of the words it covers and colour and mark compose.
 */
function codeHtmlOf({ coloured, kind }: { readonly coloured: ColouredLine; readonly kind: DiffLine['kind'] }): string {
  if (coloured.marks.length === 0 || (kind !== 'add' && kind !== 'del')) return tokensHtml({ tokens: coloured.tokens })
  return segmentsOf({ marks: coloured.marks, length: tokensLength({ tokens: coloured.tokens }) })
    .map((segment: MarkSegment): string => {
      const html: string = tokensHtml({ tokens: splitTokensAt({ tokens: coloured.tokens, start: segment.start, end: segment.end }) })
      return segment.isMarked ? `<span class="${WORD_MARK_CLASS[kind]}">${html}</span>` : html
    })
    .join('')
}

interface MarkSegment extends MarkRange {
  readonly isMarked: boolean
}

/** The whole line as alternating unmarked and marked runs. */
function segmentsOf({ marks, length }: { readonly marks: readonly MarkRange[]; readonly length: number }): MarkSegment[] {
  const segments: MarkSegment[] = []
  let offset: number = 0
  for (const mark of marks) {
    if (mark.start > offset) segments.push({ start: offset, end: mark.start, isMarked: false })
    if (mark.end > mark.start) segments.push({ start: mark.start, end: mark.end, isMarked: true })
    offset = mark.end
  }
  if (offset < length) segments.push({ start: offset, end: length, isMarked: false })
  return segments
}

/** The parts of the tokens that fall in `[start, end)`, each keeping its token's class. */
export function splitTokensAt({ tokens, start, end }: { readonly tokens: readonly HighlightedToken[]; readonly start: number; readonly end: number }): HighlightedToken[] {
  const pieces: HighlightedToken[] = []
  let tokenStart: number = 0
  for (const token of tokens) {
    const tokenEnd: number = tokenStart + token.text.length
    const from: number = Math.max(start, tokenStart)
    const to: number = Math.min(end, tokenEnd)
    if (from < to) pieces.push({ text: token.text.slice(from - tokenStart, to - tokenStart), className: token.className })
    tokenStart = tokenEnd
  }
  return pieces
}

function tokensLength({ tokens }: { readonly tokens: readonly HighlightedToken[] }): number {
  return tokens.reduce((length: number, token: HighlightedToken): number => length + token.text.length, 0)
}

function tokensHtml({ tokens }: { readonly tokens: readonly HighlightedToken[] }): string {
  return tokens
    .map((token: HighlightedToken): string =>
      token.className === null ? escapeHtml(token.text) : `<span class="${escapeHtml(token.className)}">${escapeHtml(token.text)}</span>`
    )
    .join('')
}

const HTML_ESCAPES: Readonly<Record<string, string>> = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }

function escapeHtml(text: string): string {
  return text.replace(/[&<>"']/g, (character: string): string => HTML_ESCAPES[character])
}
