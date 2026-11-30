import { diffWordsWithSpace, type ChangeObject } from 'diff'
import hljs from 'highlight.js/lib/common'
import '../styles/diff.css'
import { SourceRegistry } from './sourceRegistry'

/**
 * GitHub-style view of a unified diff (113.a.2.10 §4). `renderCodeDiff` returns HTML only. renderMarkdown
 * passes it through DOMPurify like all Markdown, so every piece of text written here is escaped.
 * Both layouts are built into one table per file, so the Split/Unified toggle only flips an attribute.
 *
 * The chat rebuilds its DOM from cached HTML on every change. So the card carries only a key: the raw
 * diff for Copy and the layout the user chose are kept in this module and found again by that key.
 */

export interface RenderCodeDiffOptions {
  readonly source: string
  /** The fence's second word (```diff ts). Used when the file path names no known language. */
  readonly defaultLanguage: string | null
}

/** Diffs longer than this many lines show their first lines and a "Diff truncated" row (113.a.2.10 §5). */
export const MAX_DIFF_LINES: number = 5_000
/** Diffs whose text is larger than this many UTF-8 bytes are truncated at the last whole line that fits. */
export const MAX_DIFF_BYTES: number = 1_048_576

/**
 * Word marks are skipped on longer lines. A word diff compares every word with every other word, so one
 * very long minified line would stall the render.
 */
const WORD_DIFF_MAX_CHARS: number = 2_000
/** The attribute that carries a diff card's key. `rawDiffFor` and the layout memory read it. */
const DIFF_KEY_ATTRIBUTE: string = 'data-diff-key'
/** How many raw diffs stay available to Copy. Each is at most MAX_DIFF_BYTES, so this bounds the memory used. */
const RAW_DIFF_LIMIT: number = 50
const UNNAMED_FILE_LABEL: string = 'Changes'
const NO_NEWLINE_TEXT: string = 'No newline at end of file'
const MINUS_SIGN: string = '−'
const SPLIT_LAYOUT: 'split' = 'split'
const UNIFIED_LAYOUT: 'unified' = 'unified'
const NEWLINE_BYTES: number = 1
const UTF8_ENCODER: TextEncoder = new TextEncoder()

/** Language by file extension. Each value is a name registered in `highlight.js/lib/common`. */
const LANGUAGE_BY_EXTENSION: ReadonlyMap<string, string> = new Map<string, string>([
  ['ts', 'typescript'],
  ['tsx', 'typescript'],
  ['mts', 'typescript'],
  ['cts', 'typescript'],
  ['js', 'javascript'],
  ['jsx', 'javascript'],
  ['mjs', 'javascript'],
  ['cjs', 'javascript'],
  ['py', 'python'],
  ['rb', 'ruby'],
  ['rs', 'rust'],
  ['go', 'go'],
  ['java', 'java'],
  ['kt', 'kotlin'],
  ['swift', 'swift'],
  ['c', 'c'],
  ['h', 'c'],
  ['cc', 'cpp'],
  ['cpp', 'cpp'],
  ['cxx', 'cpp'],
  ['hh', 'cpp'],
  ['hpp', 'cpp'],
  ['cs', 'csharp'],
  ['php', 'php'],
  ['sh', 'bash'],
  ['bash', 'bash'],
  ['zsh', 'bash'],
  ['css', 'css'],
  ['scss', 'scss'],
  ['less', 'less'],
  ['json', 'json'],
  ['yml', 'yaml'],
  ['yaml', 'yaml'],
  ['toml', 'ini'],
  ['ini', 'ini'],
  ['md', 'markdown'],
  ['markdown', 'markdown'],
  ['html', 'xml'],
  ['htm', 'xml'],
  ['xml', 'xml'],
  ['svg', 'xml'],
  ['sql', 'sql'],
  ['lua', 'lua'],
  ['pl', 'perl'],
  ['graphql', 'graphql'],
  ['gql', 'graphql'],
  ['diff', 'diff'],
  ['patch', 'diff']
])

const HUNK_HEADER_PATTERN: RegExp = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/
const GIT_HEADER_PATTERN: RegExp = /^diff --git a\/(.+) b\/(.+)$/
/** Git header lines that carry no change. They are skipped outside a hunk. */
const METADATA_PREFIXES: readonly string[] = [
  'index ',
  'old mode ',
  'new mode ',
  'new file mode ',
  'deleted file mode ',
  'similarity index ',
  'dissimilarity index ',
  'rename from ',
  'rename to ',
  'copy from ',
  'copy to ',
  'Binary files ',
  'GIT binary patch'
]
const OLD_FILE_PREFIX: string = '--- '
const NEW_FILE_PREFIX: string = '+++ '
const NO_FILE_PATH: string = '/dev/null'

const rawDiffs: SourceRegistry = new SourceRegistry({ capacity: RAW_DIFF_LIMIT })

type DiffLineKind = 'add' | 'del' | 'ctx' | 'note'

interface DiffLine {
  readonly kind: DiffLineKind
  readonly text: string
  readonly oldNumber: number | null
  readonly newNumber: number | null
}

interface DiffHunk {
  /** The `@@` line. Null for lines that came without one. */
  readonly header: string | null
  readonly lines: readonly DiffLine[]
}

interface DiffFile {
  /** The path the header shows: the new path, or the old path for a deletion. Null when the diff names none. */
  readonly path: string | null
  readonly hunks: readonly DiffHunk[]
  readonly additions: number
  readonly deletions: number
}

/** Parser state for one file. Built up line by line, then turned into a DiffFile. */
interface DraftFile {
  oldPath: string | null
  newPath: string | null
  readonly gitPath: string | null
  readonly hunks: DraftHunk[]
  additions: number
  deletions: number
}

interface DraftHunk {
  readonly header: string | null
  readonly lines: DiffLine[]
}

interface RemainingCounts {
  old: number
  new: number
}

/**
 * Reads a unified diff one line at a time. A hunk header gives exact line counts, so a `--- x` line
 * inside a hunk is a removed line, not a file header. A body with no header (a snippet) is read as
 * one hunk with no counts; its lines end at the next header line.
 */
class UnifiedDiffParser {
  private readonly files: DraftFile[] = []
  private file: DraftFile | null = null
  private hunk: DraftHunk | null = null
  /** Lines still expected in the current hunk. Null for a hunk without a header. */
  private remaining: RemainingCounts | null = null
  private oldLine: number = 1
  private newLine: number = 1

  /** Reads the line at `index` and returns how many lines it used: two for a `---` and `+++` pair. */
  accept({ lines, index }: { readonly lines: readonly string[]; readonly index: number }): number {
    const line: string = lines[index]
    if (line.startsWith('\\')) {
      this.addNote()
      return 1
    }
    if (this.isCountedBodyLine({ line })) {
      this.addBodyLine({ line })
      return 1
    }
    if (line.startsWith('diff ')) {
      this.startFile({ gitPath: gitPathOf({ line }) })
      return 1
    }
    if (isFileHeaderPair({ lines, index })) {
      this.setFileHeaders({ oldHeader: line, newHeader: lines[index + 1] })
      return 2
    }
    const hunkMatch: RegExpExecArray | null = HUNK_HEADER_PATTERN.exec(line)
    if (hunkMatch !== null) {
      this.startHunk({ header: line, match: hunkMatch })
      return 1
    }
    if (isMetadataLine({ line })) return 1
    this.addBodyLine({ line })
    return 1
  }

  finish(): DiffFile[] {
    return this.files.map(
      (file: DraftFile): DiffFile => ({
        path: file.newPath ?? file.oldPath ?? file.gitPath,
        hunks: file.hunks,
        additions: file.additions,
        deletions: file.deletions
      })
    )
  }

  private isCountedBodyLine({ line }: { readonly line: string }): boolean {
    return this.remaining !== null && hasLinesLeft({ remaining: this.remaining }) && isBodyPrefixed({ line })
  }

  private currentFile(): DraftFile {
    return this.file ?? this.startFile({ gitPath: null })
  }

  private startFile({ gitPath }: { readonly gitPath: string | null }): DraftFile {
    const file: DraftFile = { oldPath: null, newPath: null, gitPath, hunks: [], additions: 0, deletions: 0 }
    this.files.push(file)
    this.file = file
    this.hunk = null
    this.remaining = null
    this.oldLine = 1
    this.newLine = 1
    return file
  }

  /** A `---`/`+++` pair names the sides of a file. It starts a new file only after the last one had hunks. */
  private setFileHeaders({ oldHeader, newHeader }: { readonly oldHeader: string; readonly newHeader: string }): void {
    const file: DraftFile = this.file !== null && this.file.hunks.length === 0 ? this.file : this.startFile({ gitPath: null })
    file.oldPath = pathFromHeader({ header: oldHeader, prefix: 'a/' })
    file.newPath = pathFromHeader({ header: newHeader, prefix: 'b/' })
  }

  private startHunk({ header, match }: { readonly header: string; readonly match: RegExpExecArray }): void {
    const file: DraftFile = this.currentFile()
    const hunk: DraftHunk = { header, lines: [] }
    file.hunks.push(hunk)
    this.hunk = hunk
    this.oldLine = Number(match[1])
    this.newLine = Number(match[3])
    this.remaining = { old: countOf({ group: match[2] }), new: countOf({ group: match[4] }) }
  }

  /** A body line with no open hunk starts a hunk without a header, so a bare `-x`/`+y` snippet still renders. */
  private openHunk(): DraftHunk {
    if (this.hunk !== null && (this.remaining === null || hasLinesLeft({ remaining: this.remaining }))) return this.hunk
    const file: DraftFile = this.currentFile()
    const hunk: DraftHunk = { header: null, lines: [] }
    file.hunks.push(hunk)
    this.hunk = hunk
    this.remaining = null
    return hunk
  }

  private addBodyLine({ line }: { readonly line: string }): void {
    const hunk: DraftHunk = this.openHunk()
    const file: DraftFile = this.currentFile()
    const kind: 'add' | 'del' | 'ctx' = bodyKindOf({ line })
    hunk.lines.push({
      kind,
      text: bodyTextOf({ line, kind }),
      oldNumber: kind === 'add' ? null : this.oldLine,
      newNumber: kind === 'del' ? null : this.newLine
    })
    if (kind !== 'add') this.oldLine += 1
    if (kind !== 'del') this.newLine += 1
    if (kind === 'add') file.additions += 1
    if (kind === 'del') file.deletions += 1
    this.spendCounts({ kind })
  }

  private spendCounts({ kind }: { readonly kind: 'add' | 'del' | 'ctx' }): void {
    if (this.remaining === null) return
    if (kind !== 'del') this.remaining.new = Math.max(0, this.remaining.new - 1)
    if (kind !== 'add') this.remaining.old = Math.max(0, this.remaining.old - 1)
  }

  /** A `\ No newline` marker belongs to the hunk it follows, even when that hunk's counts are spent. */
  private addNote(): void {
    const hunk: DraftHunk = this.hunk ?? this.openHunk()
    hunk.lines.push({ kind: 'note', text: NO_NEWLINE_TEXT, oldNumber: null, newNumber: null })
  }
}

function isMetadataLine({ line }: { readonly line: string }): boolean {
  return METADATA_PREFIXES.some((prefix: string): boolean => line.startsWith(prefix))
}

function hasLinesLeft({ remaining }: { readonly remaining: RemainingCounts }): boolean {
  return remaining.old > 0 || remaining.new > 0
}

/** Body lines start with `+`, `-` or a space. An empty line is an empty context line. */
function isBodyPrefixed({ line }: { readonly line: string }): boolean {
  return line === '' || line.startsWith('+') || line.startsWith('-') || line.startsWith(' ')
}

function bodyKindOf({ line }: { readonly line: string }): 'add' | 'del' | 'ctx' {
  if (line.startsWith('+')) return 'add'
  if (line.startsWith('-')) return 'del'
  return 'ctx'
}

/** A context line that lacks its leading space is kept whole rather than losing its first character. */
function bodyTextOf({ line, kind }: { readonly line: string; readonly kind: 'add' | 'del' | 'ctx' }): string {
  if (kind === 'ctx') return line.startsWith(' ') ? line.slice(1) : line
  return line.slice(1)
}

function countOf({ group }: { readonly group: string | undefined }): number {
  return group === undefined ? 1 : Number(group)
}

function gitPathOf({ line }: { readonly line: string }): string | null {
  return GIT_HEADER_PATTERN.exec(line)?.[2] ?? null
}

function isFileHeaderPair({ lines, index }: { readonly lines: readonly string[]; readonly index: number }): boolean {
  return lines[index].startsWith(OLD_FILE_PREFIX) && (lines[index + 1] ?? '').startsWith(NEW_FILE_PREFIX)
}

/** Reads the path after `--- ` or `+++ `. A timestamp after a tab (plain `diff -u`) is dropped; `/dev/null` means no path. */
function pathFromHeader({ header, prefix }: { readonly header: string; readonly prefix: string }): string | null {
  const value: string = header.slice(4).split('\t')[0].trim()
  if (value === NO_FILE_PATH) return null
  return value.startsWith(prefix) ? value.slice(prefix.length) : value
}

/**
 * Splits the text into lines, dropping one final newline and any carriage return before a newline. Empty text
 * has no lines. The copied raw diff is built from these lines, so it carries no carriage returns either.
 */
function diffLinesOf({ source }: { readonly source: string }): string[] {
  const body: string = source.endsWith('\n') ? source.slice(0, -1) : source
  return body === '' ? [] : body.split('\n').map(stripCarriageReturn)
}

interface LimitedDiffLines {
  readonly shown: readonly string[]
  readonly truncation: DiffTruncation | null
}

interface DiffTruncation {
  readonly shownLines: number
  readonly totalLines: number
}

/** Keeps at most MAX_DIFF_LINES lines and MAX_DIFF_BYTES bytes, cut at a line boundary. */
function limitDiffLines({ lines }: { readonly lines: readonly string[] }): LimitedDiffLines {
  const shown: string[] = []
  let bytes: number = 0
  for (const line of lines) {
    if (shown.length === MAX_DIFF_LINES) break
    bytes += UTF8_ENCODER.encode(line).byteLength + NEWLINE_BYTES
    if (bytes > MAX_DIFF_BYTES) break
    shown.push(line)
  }
  if (shown.length === lines.length) return { shown, truncation: null }
  return { shown, truncation: { shownLines: shown.length, totalLines: lines.length } }
}

/** Renders a unified diff (the body of a ```diff fence, or a /diff result) as a card of file sections. */
export function renderCodeDiff({ source, defaultLanguage }: RenderCodeDiffOptions): string {
  const limited: LimitedDiffLines = limitDiffLines({ lines: diffLinesOf({ source }) })
  const files: DiffFile[] = parseFiles({ lines: limited.shown })
  const diffKey: string = rawDiffs.register({ source: limited.shown.join('\n') })
  return renderDiffCard({ diffKey, files, defaultLanguage, truncation: limited.truncation })
}

function parseFiles({ lines }: { readonly lines: readonly string[] }): DiffFile[] {
  const parser: UnifiedDiffParser = new UnifiedDiffParser()
  let index: number = 0
  while (index < lines.length) {
    index += parser.accept({ lines, index })
  }
  return parser.finish()
}

function stripCarriageReturn(line: string): string {
  return line.endsWith('\r') ? line.slice(0, -1) : line
}

/** One line of a rendered diff: the parsed line plus the HTML of its code. */
interface RenderedLine {
  readonly line: DiffLine
  readonly codeHtml: string
}

/** A run of removed and added lines: the removed lines come first, as in the unified view. */
interface ChangeGroup {
  readonly kind: 'change'
  readonly removed: DiffLine[]
  readonly added: DiffLine[]
}

interface PlainGroup {
  readonly kind: 'line'
  readonly line: DiffLine
}

interface RenderedChange {
  readonly kind: 'change'
  readonly removed: readonly RenderedLine[]
  readonly added: readonly RenderedLine[]
}

interface RenderedPlain {
  readonly kind: 'line'
  readonly rendered: RenderedLine
}

type RenderedSegment = RenderedChange | RenderedPlain

interface RenderedHunk {
  readonly header: string | null
  readonly segments: readonly RenderedSegment[]
}

interface RenderDiffCardOptions {
  /** The key of the raw diff this card shows. It is hex, so it needs no escaping. */
  readonly diffKey: string
  readonly files: readonly DiffFile[]
  readonly defaultLanguage: string | null
  readonly truncation: DiffTruncation | null
}

function renderDiffCard({ diffKey, files, defaultLanguage, truncation }: RenderDiffCardOptions): string {
  const notice: string | null = truncation === null ? null : truncationNoticeText({ truncation })
  const sections: string[] = files.map((file: DiffFile, index: number): string =>
    renderFileSection({
      file,
      defaultLanguage,
      trailingNotice: index === files.length - 1 ? notice : null
    })
  )
  const standaloneNotice: string = files.length === 0 && notice !== null ? `<p class="diff-notice">${escapeHtml(notice)}</p>` : ''
  return [
    `<figure class="codecard codecard--diff" ${DIFF_KEY_ATTRIBUTE}="${diffKey}">`,
    '<figcaption class="codecard__bar">',
    '<span class="lang">diff</span>',
    '<button class="btn btn--ghost" type="button" data-action="copy-diff">Copy</button>',
    '</figcaption>',
    ...sections,
    standaloneNotice,
    '</figure>',
    ''
  ].join('')
}

function truncationNoticeText({ truncation }: { readonly truncation: DiffTruncation }): string {
  return `Diff truncated: showing the first ${truncation.shownLines} of ${truncation.totalLines} lines.`
}

interface RenderFileSectionOptions {
  readonly file: DiffFile
  readonly defaultLanguage: string | null
  readonly trailingNotice: string | null
}

function renderFileSection({ file, defaultLanguage, trailingNotice }: RenderFileSectionOptions): string {
  const language: string | null = languageFor({ path: file.path, defaultLanguage })
  const hunks: RenderedHunk[] = file.hunks.map((hunk: DiffHunk): RenderedHunk => renderHunk({ hunk, language }))
  const noticeRow: string = trailingNotice === null ? '' : fullWidthRowHtml({ kind: 'truncated', text: trailingNotice })
  const unifiedRows: string = hunks.map((hunk: RenderedHunk): string => unifiedRowsHtml({ hunk })).join('') + noticeRow
  const splitRows: string = hunks.map((hunk: RenderedHunk): string => splitRowsHtml({ hunk })).join('') + noticeRow
  return [
    `<section class="diff-file" data-layout="${UNIFIED_LAYOUT}">`,
    '<header class="diff-file__head">',
    `<span class="diff-file__path">${escapeHtml(file.path ?? UNNAMED_FILE_LABEL)}</span>`,
    '<span class="diff-file__stats">',
    `<span class="diff-stat diff-stat--add">+${file.additions}</span>`,
    `<span class="diff-stat diff-stat--del">${MINUS_SIGN}${file.deletions}</span>`,
    '</span>',
    '<button class="btn btn--ghost diff-file__toggle" type="button" data-action="diff-layout" aria-pressed="false">Split</button>',
    '</header>',
    '<div class="diff-scroll">',
    '<table class="diff-table">',
    `<tbody class="diff-rows diff-rows--unified">${unifiedRows}</tbody>`,
    `<tbody class="diff-rows diff-rows--split">${splitRows}</tbody>`,
    '</table>',
    '</div>',
    '</section>',
    ''
  ].join('')
}

/** The language of a file: its extension when known, else the fence's second word, else none (plain text). */
function languageFor({ path, defaultLanguage }: { readonly path: string | null; readonly defaultLanguage: string | null }): string | null {
  const fromPath: string | undefined = path === null ? undefined : LANGUAGE_BY_EXTENSION.get(extensionOf({ path }))
  const candidates: ReadonlyArray<string | null | undefined> = [fromPath, defaultLanguage]
  return candidates.find((candidate: string | null | undefined): candidate is string => isHighlightable({ name: candidate })) ?? null
}

function isHighlightable({ name }: { readonly name: string | null | undefined }): boolean {
  return name !== null && name !== undefined && hljs.getLanguage(name) !== undefined
}

function extensionOf({ path }: { readonly path: string }): string {
  const fileName: string = path.slice(path.lastIndexOf('/') + 1)
  const dotIndex: number = fileName.lastIndexOf('.')
  return dotIndex < 0 ? '' : fileName.slice(dotIndex + 1).toLowerCase()
}

function renderHunk({ hunk, language }: { readonly hunk: DiffHunk; readonly language: string | null }): RenderedHunk {
  return { header: hunk.header, segments: segmentsOf({ lines: hunk.lines, language }) }
}

/** Groups each run of removed and added lines into one change, so their word marks can pair up. */
function segmentsOf({ lines, language }: { readonly lines: readonly DiffLine[]; readonly language: string | null }): RenderedSegment[] {
  return groupLines({ lines }).map((group: ChangeGroup | PlainGroup): RenderedSegment => renderGroup({ group, language }))
}

function groupLines({ lines }: { readonly lines: readonly DiffLine[] }): Array<ChangeGroup | PlainGroup> {
  const groups: Array<ChangeGroup | PlainGroup> = []
  for (const line of lines) {
    if (line.kind !== 'add' && line.kind !== 'del') {
      groups.push({ kind: 'line', line })
      continue
    }
    const last: ChangeGroup | PlainGroup | undefined = groups[groups.length - 1]
    if (last?.kind === 'change') {
      if (line.kind === 'add') last.added.push(line)
      else last.removed.push(line)
      continue
    }
    groups.push({ kind: 'change', removed: line.kind === 'del' ? [line] : [], added: line.kind === 'add' ? [line] : [] })
  }
  return groups
}

function renderGroup({ group, language }: { readonly group: ChangeGroup | PlainGroup; readonly language: string | null }): RenderedSegment {
  if (group.kind === 'line') return { kind: 'line', rendered: { line: group.line, codeHtml: highlightLine({ text: group.line.text, language }) } }
  const marks: Map<DiffLine, string> = wordMarksByLine({ removed: group.removed, added: group.added })
  const renderLine = (line: DiffLine): RenderedLine => ({
    line,
    codeHtml: marks.get(line) ?? highlightLine({ text: line.text, language })
  })
  return { kind: 'change', removed: group.removed.map(renderLine), added: group.added.map(renderLine) }
}

/**
 * Pairs the first removed line with the first added line, the second with the second, and so on. Each pair
 * gets word marks where the words differ. Lines past the shorter run get none.
 */
function wordMarksByLine({ removed, added }: { readonly removed: readonly DiffLine[]; readonly added: readonly DiffLine[] }): Map<DiffLine, string> {
  const marks: Map<DiffLine, string> = new Map<DiffLine, string>()
  const pairCount: number = Math.min(removed.length, added.length)
  for (let index: number = 0; index < pairCount; index += 1) {
    const changes: ChangeObject<string>[] | null = wordChangesFor({ removedText: removed[index].text, addedText: added[index].text })
    if (changes === null) continue
    marks.set(removed[index], wordMarkedHtml({ changes, side: 'removed' }))
    marks.set(added[index], wordMarkedHtml({ changes, side: 'added' }))
  }
  return marks
}

/** The word diff of a pair, or null when the pair has no changed words or is too long to compare. */
function wordChangesFor({ removedText, addedText }: { readonly removedText: string; readonly addedText: string }): ChangeObject<string>[] | null {
  if (removedText.length > WORD_DIFF_MAX_CHARS || addedText.length > WORD_DIFF_MAX_CHARS) return null
  const changes: ChangeObject<string>[] = diffWordsWithSpace(removedText, addedText)
  return changes.some((change: ChangeObject<string>): boolean => change.added === true || change.removed === true) ? changes : null
}

type ChangeSide = 'removed' | 'added'

const WORD_MARK_CLASS: Record<ChangeSide, string> = {
  removed: 'diff-word--del',
  added: 'diff-word--add'
}

/** The text of one side of a pair, with the words that changed on that side wrapped in a mark. */
function wordMarkedHtml({ changes, side }: { readonly changes: readonly ChangeObject<string>[]; readonly side: ChangeSide }): string {
  return changes
    .filter((change: ChangeObject<string>): boolean => (side === 'removed' ? change.added !== true : change.removed !== true))
    .map((change: ChangeObject<string>): string => {
      const isMarked: boolean = side === 'removed' ? change.removed === true : change.added === true
      const text: string = escapeHtml(change.value)
      return isMarked ? `<span class="${WORD_MARK_CLASS[side]}">${text}</span>` : text
    })
    .join('')
}

/** Highlights one line as the language, or escapes it when no language applies. Each line is highlighted alone. */
function highlightLine({ text, language }: { readonly text: string; readonly language: string | null }): string {
  if (language === null || text === '') return escapeHtml(text)
  return hljs.highlight(text, { language, ignoreIllegals: true }).value
}

function unifiedRowsHtml({ hunk }: { readonly hunk: RenderedHunk }): string {
  return (hunk.header === null ? '' : hunkRowHtml({ header: hunk.header })) + hunk.segments.map(unifiedSegmentHtml).join('')
}

function unifiedSegmentHtml(segment: RenderedSegment): string {
  if (segment.kind === 'change') return [...segment.removed, ...segment.added].map(unifiedLineRowHtml).join('')
  if (segment.rendered.line.kind === 'note') return fullWidthRowHtml({ kind: 'note', text: segment.rendered.line.text })
  return unifiedLineRowHtml(segment.rendered)
}

function unifiedLineRowHtml(rendered: RenderedLine): string {
  const { line, codeHtml } = rendered
  return [
    `<tr class="diff-line diff-line--${line.kind}">`,
    `<td class="diff-num">${numberText({ value: line.oldNumber })}</td>`,
    `<td class="diff-num">${numberText({ value: line.newNumber })}</td>`,
    `<td class="diff-sign">${signOf({ kind: line.kind })}</td>`,
    `<td class="diff-code">${codeHtml}</td>`,
    '</tr>'
  ].join('')
}

function splitRowsHtml({ hunk }: { readonly hunk: RenderedHunk }): string {
  return (hunk.header === null ? '' : hunkRowHtml({ header: hunk.header })) + hunk.segments.map(splitSegmentHtml).join('')
}

/** A context line sits on both sides. A change pairs removed and added lines row by row. */
function splitSegmentHtml(segment: RenderedSegment): string {
  if (segment.kind === 'line') {
    if (segment.rendered.line.kind === 'note') return fullWidthRowHtml({ kind: 'note', text: segment.rendered.line.text })
    return splitRowHtml({ left: segment.rendered, right: segment.rendered })
  }
  const rowCount: number = Math.max(segment.removed.length, segment.added.length)
  return Array.from({ length: rowCount }, (_: unknown, index: number): string =>
    splitRowHtml({ left: segment.removed[index] ?? null, right: segment.added[index] ?? null })
  ).join('')
}

function splitRowHtml({ left, right }: { readonly left: RenderedLine | null; readonly right: RenderedLine | null }): string {
  return [
    '<tr class="diff-line diff-line--split">',
    `<td class="diff-num">${numberText({ value: left?.line.oldNumber ?? null })}</td>`,
    splitCodeCellHtml({ rendered: left }),
    `<td class="diff-num">${numberText({ value: right?.line.newNumber ?? null })}</td>`,
    splitCodeCellHtml({ rendered: right }),
    '</tr>'
  ].join('')
}

function splitCodeCellHtml({ rendered }: { readonly rendered: RenderedLine | null }): string {
  if (rendered === null) return '<td class="diff-code diff-code--empty"></td>'
  return `<td class="diff-code diff-code--${rendered.line.kind}">${rendered.codeHtml}</td>`
}

function hunkRowHtml({ header }: { readonly header: string }): string {
  return `<tr class="diff-line diff-line--hunk"><td class="diff-hunk" colspan="4">${escapeHtml(header)}</td></tr>`
}

/** A row that spans every column: a no-newline note, or the truncation notice. */
function fullWidthRowHtml({ kind, text }: { readonly kind: 'note' | 'truncated'; readonly text: string }): string {
  return `<tr class="diff-line diff-line--${kind}"><td class="diff-note" colspan="4">${escapeHtml(text)}</td></tr>`
}

function numberText({ value }: { readonly value: number | null }): string {
  return value === null ? '' : String(value)
}

function signOf({ kind }: { readonly kind: DiffLineKind }): string {
  if (kind === 'add') return '+'
  if (kind === 'del') return '-'
  return ''
}

const HTML_ESCAPES: Readonly<Record<string, string>> = {
  '&': '&amp;',
  '<': '&lt;',
  '>': '&gt;',
  '"': '&quot;',
  "'": '&#39;'
}

function escapeHtml(text: string): string {
  return text.replace(/[&<>"']/g, (character: string): string => HTML_ESCAPES[character])
}

type DiffLayout = typeof UNIFIED_LAYOUT | typeof SPLIT_LAYOUT

const DIFF_CARD_SELECTOR: string = '.codecard--diff'
const DIFF_FILE_SELECTOR: string = '.diff-file'
const LAYOUT_BUTTON_SELECTOR: string = 'button[data-action="diff-layout"]'
/** The button names the layout a press switches to. */
const LAYOUT_BUTTON_LABEL: Record<DiffLayout, string> = { unified: 'Split', split: 'Unified' }

/**
 * The file sections the user switched to the split layout, each as its card's diff key and its position in
 * the card. A re-rendered section starts unified, so `restoreDiffLayouts` reads this to show it split again.
 */
const splitSectionKeys: Set<string> = new Set<string>()

/**
 * Flips one file section between the unified and split layouts and remembers the choice. The rows are
 * not rebuilt, so the toggle is cheap and keeps scroll position within the section.
 *
 * @param {HTMLElement} options.button - The Split/Unified button that was pressed.
 */
export function toggleDiffLayout({ button }: { readonly button: HTMLElement }): void {
  const section: HTMLElement | null = button.closest<HTMLElement>(DIFF_FILE_SELECTOR)
  if (section === null) return
  const nextLayout: DiffLayout = section.getAttribute('data-layout') === SPLIT_LAYOUT ? UNIFIED_LAYOUT : SPLIT_LAYOUT
  rememberLayout({ section, layout: nextLayout })
  showLayout({ section, layout: nextLayout })
}

/**
 * Shows every file section under `root` in the layout the user last chose for it. Call it after the chat
 * rebuilt its DOM, which resets each section to unified.
 *
 * @param {ParentNode} options.root - The subtree to scan, such as the chat column after it was rebuilt.
 */
export function restoreDiffLayouts({ root }: { readonly root: ParentNode }): void {
  if (splitSectionKeys.size === 0) return
  for (const section of root.querySelectorAll<HTMLElement>(DIFF_FILE_SELECTOR)) {
    if (splitSectionKeys.has(sectionKeyOf({ section }))) showLayout({ section, layout: SPLIT_LAYOUT })
  }
}

function rememberLayout({ section, layout }: { readonly section: HTMLElement; readonly layout: DiffLayout }): void {
  const sectionKey: string = sectionKeyOf({ section })
  if (layout === SPLIT_LAYOUT) splitSectionKeys.add(sectionKey)
  else splitSectionKeys.delete(sectionKey)
}

function showLayout({ section, layout }: { readonly section: HTMLElement; readonly layout: DiffLayout }): void {
  section.setAttribute('data-layout', layout)
  const button: HTMLElement | null = section.querySelector<HTMLElement>(LAYOUT_BUTTON_SELECTOR)
  if (button === null) return
  button.textContent = LAYOUT_BUTTON_LABEL[layout]
  button.setAttribute('aria-pressed', String(layout === SPLIT_LAYOUT))
}

/** One file section of one diff: the card's diff key and the section's position among the card's files. */
function sectionKeyOf({ section }: { readonly section: HTMLElement }): string {
  const card: HTMLElement | null = section.closest<HTMLElement>(DIFF_CARD_SELECTOR)
  const fileIndex: number = card === null ? 0 : Array.from(card.querySelectorAll(DIFF_FILE_SELECTOR)).indexOf(section)
  return `${card?.getAttribute(DIFF_KEY_ATTRIBUTE) ?? ''}:${fileIndex}`
}

/**
 * The raw diff text of the card that holds the button. Null when the button is outside a diff card, or
 * when the diff is no longer kept (more than 50 newer diffs were rendered).
 *
 * @param {HTMLElement} options.button - The Copy button of a diff card.
 * @returns {string | null} The diff as shown: truncated diffs give the shown lines only.
 */
export function rawDiffFor({ button }: { readonly button: HTMLElement }): string | null {
  const diffKey: string | null = button.closest<HTMLElement>(DIFF_CARD_SELECTOR)?.getAttribute(DIFF_KEY_ATTRIBUTE) ?? null
  return diffKey === null ? null : rawDiffs.sourceFor({ key: diffKey })
}
