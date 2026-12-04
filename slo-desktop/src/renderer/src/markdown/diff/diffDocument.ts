/**
 * The diff model (114 §4.2): the one representation of a change, whatever produced it. A ```diff fence, a /diff
 * result and an `edit`/`write` tool call each become a `DiffDocument` (`diffFromUnified`, `diffFromTexts`,
 * `diffFromToolChange`), and one renderer draws them all. The model owns no colours and no layout.
 */

/** `note` is a full-width remark inside a hunk, such as "No newline at end of file". */
export type DiffLineKind = 'add' | 'del' | 'ctx' | 'note'

export interface DiffLine {
  readonly kind: DiffLineKind
  /** Null when this side does not have the line, or numbering is unknown (edit fragments). */
  readonly oldNumber: number | null
  readonly newNumber: number | null
  /** The line without its sign and without a line break or carriage return. */
  readonly text: string
}

/** A run of unchanged lines left out of the hunks. Only known when the full text is known. */
export interface FoldedRegion {
  readonly firstOldLine: number
  readonly firstNewLine: number
  readonly lineCount: number
}

export interface DiffHunk {
  /** `@@ -a,b +c,d @@ …` for unified input; `edit 2 of 3` for tool edits; null for whole-text diffs. */
  readonly heading: string | null
  readonly lines: readonly DiffLine[]
  /** The unchanged run between the previous hunk (or the start of the file) and this one. */
  readonly foldedBefore: FoldedRegion | null
}

export type DiffFileStatus = 'modified' | 'added' | 'deleted' | 'renamed' | 'binary'

/** Both texts with line endings normalised to `\n`. `oldText` is null when the old content is unknown (a write). */
export interface DiffFullText {
  readonly oldText: string | null
  readonly newText: string
}

export interface DiffFile {
  /** The path the header shows: the new path, or the old one for a deletion. Null when the diff names none. */
  readonly path: string | null
  /** The old path when the diff names one. Differs from `path` for a rename. */
  readonly oldPath: string | null
  readonly status: DiffFileStatus
  /** A language word for the highlighter, or null. From the path extension, else the fence's second word. */
  readonly languageName: string | null
  readonly hunks: readonly DiffHunk[]
  readonly addedCount: number
  readonly removedCount: number
  /** Known for writes and text-to-text diffs. Enables whole-text colours and unchanged-line folding. */
  readonly fullText: DiffFullText | null
  /** The unchanged run after the last hunk, when the full text is known. */
  readonly foldedAfter: FoldedRegion | null
  readonly lineEndingNote: 'line_endings_changed' | null
}

/** Where a document stopped. Rendering shows the first `shownLines` diff lines and a "Diff truncated" row. */
export interface DiffTruncation {
  readonly shownLines: number
  readonly totalLines: number
  readonly reason: 'lines' | 'bytes'
}

/** How the document was produced; decides the default view (tool rows fold at 40 lines). */
export type DiffOrigin = 'fence' | 'tool_edit' | 'tool_write' | 'texts'

export interface DiffDocument {
  readonly files: readonly DiffFile[]
  readonly truncation: DiffTruncation | null
  readonly origin: DiffOrigin
  /** The fence text the document was read from (shown lines only, `\n` line breaks). Null for built documents. */
  readonly sourceText: string | null
}

/** Diffs longer than this many lines show their first lines and a "Diff truncated" row (113.a.2.10 §5). */
export const MAX_DIFF_LINES: number = 5_000
/** Diff text larger than this many UTF-8 bytes is truncated at the last whole line that fits. */
export const MAX_DIFF_BYTES: number = 1_048_576

/** Language word by file extension; each is a name the highlighter resolves. */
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

// 114.a.6
/** Extensions the diff and snippet highlighter knows (lower case, no dot); file links in replies start from these. */
export const CODE_FILE_EXTENSIONS: ReadonlySet<string> = new Set<string>(LANGUAGE_BY_EXTENSION.keys())

/**
 * The language of a file: its extension when known, else the fallback word (the fence's second word).
 *
 * @returns {string | null} A language word for the highlighter, or null for plain text.
 */
export function languageNameOf({ path, fallbackName }: { readonly path: string | null; readonly fallbackName: string | null }): string | null {
  const fromPath: string | undefined = path === null ? undefined : LANGUAGE_BY_EXTENSION.get(extensionOf({ path }))
  return fromPath ?? fallbackName
}

function extensionOf({ path }: { readonly path: string }): string {
  const fileName: string = path.slice(path.lastIndexOf('/') + 1)
  const dotIndex: number = fileName.lastIndexOf('.')
  return dotIndex < 0 ? '' : fileName.slice(dotIndex + 1).toLowerCase()
}

/** How many diff lines (all kinds) a file shows. */
export function lineCountOf({ file }: { readonly file: DiffFile }): number {
  return file.hunks.reduce((count: number, hunk: DiffHunk): number => count + hunk.lines.length, 0)
}

/**
 * The document as unified diff text, for Copy. A fence gives back the text it was read from; a built document is
 * written from its hunks (hunks without known numbers get their heading between `@@` marks).
 */
export function toUnifiedText({ document }: { readonly document: DiffDocument }): string {
  if (document.sourceText !== null) return document.sourceText
  return document.files.flatMap((file: DiffFile): string[] => unifiedLinesOf({ file })).join('\n')
}

/**
 * One file of the document as unified diff text, for the file header's Copy (114.b.D). A one-file document gives
 * the same text as {@link toUnifiedText}, so a fence still copies the text it was read from.
 *
 * @returns {string} The file's headers and hunks; empty text for an index outside the document.
 */
export function toUnifiedFileText({ document, fileIndex }: { readonly document: DiffDocument; readonly fileIndex: number }): string {
  if (document.files.length === 1) return toUnifiedText({ document })
  const file: DiffFile | undefined = document.files[fileIndex]
  return file === undefined ? '' : unifiedLinesOf({ file }).join('\n')
}

const NO_FILE_PATH: string = '/dev/null'
const UNIFIED_SIGN: Record<Exclude<DiffLineKind, 'note'>, string> = { add: '+', del: '-', ctx: ' ' }

function unifiedLinesOf({ file }: { readonly file: DiffFile }): string[] {
  const oldHeader: string = file.status === 'added' || (file.oldPath === null && file.path === null) ? NO_FILE_PATH : `a/${file.oldPath ?? file.path}`
  const newHeader: string = file.status === 'deleted' ? NO_FILE_PATH : `b/${file.path ?? file.oldPath ?? ''}`
  return [
    `--- ${oldHeader}`,
    `+++ ${newHeader}`,
    ...file.hunks.flatMap((hunk: DiffHunk): string[] => [hunkHeaderOf({ hunk }), ...hunk.lines.map(unifiedLineOf)])
  ]
}

function unifiedLineOf(line: DiffLine): string {
  return line.kind === 'note' ? `\\ ${line.text}` : UNIFIED_SIGN[line.kind] + line.text
}

/** `@@ -a,b +c,d @@` when the lines are numbered, else the heading between `@@` marks. */
function hunkHeaderOf({ hunk }: { readonly hunk: DiffHunk }): string {
  const firstOld: number | undefined = hunk.lines.find((line: DiffLine): boolean => line.oldNumber !== null)?.oldNumber ?? undefined
  const firstNew: number | undefined = hunk.lines.find((line: DiffLine): boolean => line.newNumber !== null)?.newNumber ?? undefined
  if (firstOld === undefined && firstNew === undefined) return `@@ ${hunk.heading ?? ''} @@`
  const oldCount: number = hunk.lines.filter((line: DiffLine): boolean => line.kind === 'del' || line.kind === 'ctx').length
  const newCount: number = hunk.lines.filter((line: DiffLine): boolean => line.kind === 'add' || line.kind === 'ctx').length
  return `@@ -${firstOld ?? 0},${oldCount} +${firstNew ?? 0},${newCount} @@`
}
