import { CODE_FILE_EXTENSIONS } from './diff/diffDocument'

/**
 * File links in replies (114.a.6 §6.7): an inline code span that is a whole relative file path, optionally with
 * `:line`, becomes a button that opens the file in the editor. Pure: the caller decides with `isPathLikelyInside`
 * whether the viewed worktree may hold it; the helper decides for real. A false positive costs one click and a
 * "File not found" notice.
 */

/** A path and an optional 1-based line, read from one inline code span. */
export interface FileLink {
  readonly path: string
  /** Null when the span names no line, or line 0 (open at the top). */
  readonly line: number | null
}

/** Relative path segments of word characters, `@`, `.` and `-`; a final name with a letter-led extension; `:line`. */
const FILE_LINK_PATTERN: RegExp = /^((?:[\w@.-]+\/)*[\w@.-]+\.([A-Za-z][A-Za-z0-9]{0,9}))(?::(\d{1,7}))?$/

/** Extensions a link may end in: the highlighter's code extensions plus common text and config files. */
const LINK_EXTENSIONS: ReadonlySet<string> = new Set<string>([
  ...CODE_FILE_EXTENSIONS,
  'json',
  'md',
  'txt',
  'lock',
  'toml',
  'yml',
  'yaml',
  'cfg',
  'ini',
  'env'
])

/**
 * Read a file link from the whole text of an inline code span.
 *
 * @returns {FileLink | null} The path and line, or null when the text is not a whole relative path with a known
 * extension (so `e.g.`, `v1.2`, `foo.bar()`, URLs, spaces, `..` and absolute paths stay code).
 */
export function fileLinkOf({ text }: { readonly text: string }): FileLink | null {
  const match: RegExpExecArray | null = FILE_LINK_PATTERN.exec(text)
  if (match === null) return null
  const [, path, extension, lineText] = match
  if (!LINK_EXTENSIONS.has(extension.toLowerCase()) || path.split('/').includes('..')) return null
  const line: number = lineText === undefined ? 0 : Number(lineText)
  return { path, line: line > 0 ? line : null }
}

/**
 * The button that replaces the code span. Its text stays the span's text, in `<code>`; every value is escaped, and
 * the click goes through the chat action registry (`open-in-editor`), never an inline handler.
 */
export function renderFileLinkHtml({ text, link }: { readonly text: string; readonly link: FileLink }): string {
  const lineAttribute: string = link.line === null ? '' : ` data-line="${link.line}"`
  return `<button class="file-link" type="button" data-action="open-in-editor" data-path="${escapeHtml(link.path)}"${lineAttribute} data-mode="file"><code>${escapeHtml(text)}</code></button>`
}

const HTML_ESCAPES: Readonly<Record<string, string>> = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }

function escapeHtml(text: string): string {
  return text.replace(/[&<>"']/g, (character: string): string => HTML_ESCAPES[character])
}
