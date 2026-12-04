import {
  MAX_DIFF_BYTES,
  MAX_DIFF_LINES,
  languageNameOf,
  type DiffDocument,
  type DiffFile,
  type DiffFileStatus,
  type DiffHunk,
  type DiffLine,
  type DiffTruncation
} from './diffDocument'

/**
 * A unified diff (a ```diff fence or a /diff result) as a `DiffDocument` (114 §4.2). The parser moved here from
 * `codeDiff.ts` (113.a.2.10 §4) unchanged in what it accepts: git and plain `diff -u` headers, several files, and a
 * bare `-x`/`+y` snippet with no header at all.
 */

export interface DiffFromUnifiedOptions {
  /** The diff text. Carriage returns before line breaks are dropped. */
  readonly source: string
  /** The fence's second word (```diff ts): the language of a file whose path names none. */
  readonly defaultLanguageName: string | null
}

/**
 * Read a unified diff. Never throws: lines that fit no rule are body lines of an open hunk.
 *
 * @returns {DiffDocument} The files of the diff, cut at {@link MAX_DIFF_LINES} lines or {@link MAX_DIFF_BYTES} bytes.
 */
export function diffFromUnified({ source, defaultLanguageName }: DiffFromUnifiedOptions): DiffDocument {
  const limited: LimitedDiffLines = limitDiffLines({ lines: diffLinesOf({ source }) })
  const parser: UnifiedDiffParser = new UnifiedDiffParser()
  let index: number = 0
  while (index < limited.shown.length) index += parser.accept({ lines: limited.shown, index })
  return {
    files: parser.finish({ defaultLanguageName }),
    truncation: limited.truncation,
    origin: 'fence',
    sourceText: limited.shown.join('\n')
  }
}

const HUNK_HEADER_PATTERN: RegExp = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/
const GIT_HEADER_PATTERN: RegExp = /^diff --git a\/(.+) b\/(.+)$/
/** Git header lines that carry no change. They are skipped outside a hunk; some of them set the file's status. */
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
const NO_NEWLINE_TEXT: string = 'No newline at end of file'
const NEWLINE_BYTES: number = 1
const UTF8_ENCODER: TextEncoder = new TextEncoder()

/** Parser state for one file. Built up line by line, then turned into a DiffFile. */
interface DraftFile {
  oldPath: string | null
  newPath: string | null
  readonly gitOldPath: string | null
  readonly gitNewPath: string | null
  readonly hunks: DraftHunk[]
  addedCount: number
  removedCount: number
  /** Set by git metadata lines (`new file mode`, `rename from`, `Binary files`) and `/dev/null` headers. */
  statusHint: DiffFileStatus | null
}

interface DraftHunk {
  readonly heading: string | null
  readonly lines: DiffLine[]
}

interface RemainingCounts {
  old: number
  new: number
}

/** Metadata lines that tell the file's status. */
const STATUS_BY_METADATA_PREFIX: ReadonlyArray<readonly [string, DiffFileStatus]> = [
  ['new file mode ', 'added'],
  ['deleted file mode ', 'deleted'],
  ['rename from ', 'renamed'],
  ['Binary files ', 'binary'],
  ['GIT binary patch', 'binary']
]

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
      this.startFile({ gitHeader: GIT_HEADER_PATTERN.exec(line) })
      return 1
    }
    if (isFileHeaderPair({ lines, index })) {
      this.setFileHeaders({ oldHeader: line, newHeader: lines[index + 1] })
      return 2
    }
    const hunkMatch: RegExpExecArray | null = HUNK_HEADER_PATTERN.exec(line)
    if (hunkMatch !== null) {
      this.startHunk({ heading: line, match: hunkMatch })
      return 1
    }
    if (isMetadataLine({ line })) {
      this.noteMetadata({ line })
      return 1
    }
    this.addBodyLine({ line })
    return 1
  }

  finish({ defaultLanguageName }: { readonly defaultLanguageName: string | null }): DiffFile[] {
    return this.files.map((file: DraftFile): DiffFile => {
      const path: string | null = file.newPath ?? file.oldPath ?? file.gitNewPath
      return {
        path,
        oldPath: file.oldPath ?? (file.statusHint === 'added' ? null : file.gitOldPath),
        status: file.statusHint ?? 'modified',
        languageName: languageNameOf({ path, fallbackName: defaultLanguageName }),
        hunks: file.hunks.map((hunk: DraftHunk): DiffHunk => ({ heading: hunk.heading, lines: hunk.lines, foldedBefore: null })),
        addedCount: file.addedCount,
        removedCount: file.removedCount,
        fullText: null,
        foldedAfter: null,
        lineEndingNote: isLineEndingOnlyChange({ hunks: file.hunks }) ? 'line_endings_changed' : null
      }
    })
  }

  private isCountedBodyLine({ line }: { readonly line: string }): boolean {
    return this.remaining !== null && hasLinesLeft({ remaining: this.remaining }) && isBodyPrefixed({ line })
  }

  private currentFile(): DraftFile {
    return this.file ?? this.startFile({ gitHeader: null })
  }

  private startFile({ gitHeader }: { readonly gitHeader: RegExpExecArray | null }): DraftFile {
    const file: DraftFile = {
      oldPath: null,
      newPath: null,
      gitOldPath: gitHeader?.[1] ?? null,
      gitNewPath: gitHeader?.[2] ?? null,
      hunks: [],
      addedCount: 0,
      removedCount: 0,
      statusHint: null
    }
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
    const file: DraftFile = this.file !== null && this.file.hunks.length === 0 ? this.file : this.startFile({ gitHeader: null })
    file.oldPath = pathFromHeader({ header: oldHeader, prefix: 'a/' })
    file.newPath = pathFromHeader({ header: newHeader, prefix: 'b/' })
    if (file.oldPath === null && file.newPath !== null) file.statusHint = 'added'
    if (file.newPath === null && file.oldPath !== null) file.statusHint = 'deleted'
  }

  private noteMetadata({ line }: { readonly line: string }): void {
    const status: DiffFileStatus | undefined = STATUS_BY_METADATA_PREFIX.find(([prefix]) => line.startsWith(prefix))?.[1]
    if (status !== undefined) this.currentFile().statusHint = status
  }

  private startHunk({ heading, match }: { readonly heading: string; readonly match: RegExpExecArray }): void {
    const file: DraftFile = this.currentFile()
    const hunk: DraftHunk = { heading, lines: [] }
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
    const hunk: DraftHunk = { heading: null, lines: [] }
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
    if (kind === 'add') file.addedCount += 1
    if (kind === 'del') file.removedCount += 1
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

/**
 * True when every run of removed lines is followed by the same lines added, in order. Carriage returns were dropped
 * when the text was split, so such a file changed only its line endings (or its final newline) (114 §4.8, 114.b.D).
 * A line moved to another hunk is a removed run and a separate added run, so it is a real change.
 */
function isLineEndingOnlyChange({ hunks }: { readonly hunks: readonly DraftHunk[] }): boolean {
  const runs: ChangeRun[] = hunks.flatMap((hunk: DraftHunk): ChangeRun[] => changeRunsOf({ lines: hunk.lines }))
  return runs.length > 0 && runs.every((run: ChangeRun): boolean => run.isRestoredUnchanged())
}

/** One run of removed lines and the added lines right after it. */
class ChangeRun {
  readonly removed: string[] = []
  readonly added: string[] = []

  /** True when the added lines are the removed lines, in order. */
  isRestoredUnchanged(): boolean {
    return this.removed.length === this.added.length && this.removed.every((text: string, index: number): boolean => text === this.added[index])
  }
}

/** The change runs of a hunk. A context line ends a run; a no-newline note does not. */
function changeRunsOf({ lines }: { readonly lines: readonly DiffLine[] }): ChangeRun[] {
  const runs: ChangeRun[] = []
  let run: ChangeRun | null = null
  for (const line of lines) {
    if (line.kind === 'ctx') run = null
    if (line.kind !== 'add' && line.kind !== 'del') continue
    if (run === null || (line.kind === 'del' && run.added.length > 0)) {
      run = new ChangeRun()
      runs.push(run)
    }
    if (line.kind === 'del') run.removed.push(line.text)
    else run.added.push(line.text)
  }
  return runs
}

function countOf({ group }: { readonly group: string | undefined }): number {
  return group === undefined ? 1 : Number(group)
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
 * has no lines. The copied text is built from these lines, so it carries no carriage returns either.
 */
function diffLinesOf({ source }: { readonly source: string }): string[] {
  const body: string = source.endsWith('\n') ? source.slice(0, -1) : source
  return body === '' ? [] : body.split('\n').map((line: string): string => (line.endsWith('\r') ? line.slice(0, -1) : line))
}

interface LimitedDiffLines {
  readonly shown: readonly string[]
  readonly truncation: DiffTruncation | null
}

/** Keeps at most MAX_DIFF_LINES lines and MAX_DIFF_BYTES bytes, cut at a line boundary. */
function limitDiffLines({ lines }: { readonly lines: readonly string[] }): LimitedDiffLines {
  const shown: string[] = []
  let bytes: number = 0
  let reason: DiffTruncation['reason'] = 'lines'
  for (const line of lines) {
    if (shown.length === MAX_DIFF_LINES) break
    bytes += UTF8_ENCODER.encode(line).byteLength + NEWLINE_BYTES
    if (bytes > MAX_DIFF_BYTES) {
      reason = 'bytes'
      break
    }
    shown.push(line)
  }
  if (shown.length === lines.length) return { shown, truncation: null }
  return { shown, truncation: { shownLines: shown.length, totalLines: lines.length, reason } }
}
