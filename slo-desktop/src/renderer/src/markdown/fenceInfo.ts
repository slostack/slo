/**
 * The text after a fence's opening backticks (114 §3.2), such as `ts src/auth/session.ts:40 {4-6}`.
 * Parsing never fails: a field that does not follow its rule is left at its default, so the card still renders.
 * Which kind of fence this is (code, mermaid, diff) is decided elsewhere, by `fenceKindOf`.
 */

/** One run of lines, 1-based within the snippet, both ends included. */
export interface LineRange {
  readonly first: number
  readonly last: number
}

/** The parsed info string. */
export interface FenceInfo {
  /** The info string as written. A card keeps it so the card can be built again from its own DOM. */
  readonly text: string
  /** First word, lower-cased. Null when the fence has no language. */
  readonly languageName: string | null
  /** From `title="…"` or the first path-like word. Null when absent. */
  readonly fileName: string | null
  /** From `path:40`. 1 when absent or outside 1..1,000,000. */
  readonly startLine: number
  /** From `{3-5,9}`. Empty when absent or when any part breaks a rule (never a partial guess). */
  readonly highlightedLines: readonly LineRange[]
}

export interface ParseFenceInfoOptions {
  /** The whole info string after the opening backticks. */
  readonly text: string
}

const MAX_START_LINE: number = 1_000_000
const MAX_HIGHLIGHTED_RANGES: number = 100
const TITLE_PATTERN: RegExp = /title="([^"]*)"/
const TRAILING_LINE_NUMBER: RegExp = /:(\d+)$/
const RANGE_PATTERN: RegExp = /^(\d+)(?:-(\d+))?$/

/**
 * Parse a fence info string into its four fields.
 *
 * @param {string} text - The info string, untrusted.
 * @returns {FenceInfo} The fields; invalid parts fall back to their defaults.
 */
export function parseFenceInfo({ text }: ParseFenceInfoOptions): FenceInfo {
  const title: string | null = TITLE_PATTERN.exec(text)?.[1] ?? null
  const words: string[] = text.replace(TITLE_PATTERN, ' ').trim().split(/\s+/).filter((word: string): boolean => word !== '')
  const pathWord: string | null = words.slice(1).find(isPathLike) ?? null
  const rangesWord: string | undefined = words.slice(1).find((word: string): boolean => word.startsWith('{') && word.endsWith('}'))
  return {
    text,
    languageName: words.length > 0 ? words[0].toLowerCase() : null,
    fileName: title ?? (pathWord === null ? null : pathWord.replace(TRAILING_LINE_NUMBER, '')),
    startLine: pathWord === null ? 1 : startLineOf({ pathWord }),
    highlightedLines: rangesWord === undefined ? [] : parseRanges({ body: rangesWord.slice(1, -1) })
  }
}

/** A later word names a file when it contains `/` or `.` and is not a range or a `title=` word. */
function isPathLike(word: string): boolean {
  if (word.startsWith('{') || word.startsWith('title=')) return false
  return word.includes('/') || word.includes('.')
}

function startLineOf({ pathWord }: { readonly pathWord: string }): number {
  const digits: string | undefined = TRAILING_LINE_NUMBER.exec(pathWord)?.[1]
  const line: number = digits === undefined ? 1 : Number(digits)
  return line >= 1 && line <= MAX_START_LINE ? line : 1
}

/** `3-5,9` → two ranges. Any invalid, backwards, overlapping or excess range drops them all. */
function parseRanges({ body }: { readonly body: string }): readonly LineRange[] {
  const parts: string[] = body.split(',')
  if (parts.length > MAX_HIGHLIGHTED_RANGES) return []
  const ranges: LineRange[] = []
  for (const part of parts) {
    const range: LineRange | null = parseRange({ part: part.trim() })
    const previous: LineRange | undefined = ranges[ranges.length - 1]
    if (range === null || (previous !== undefined && range.first <= previous.last)) return []
    ranges.push(range)
  }
  return ranges
}

function parseRange({ part }: { readonly part: string }): LineRange | null {
  const match: RegExpExecArray | null = RANGE_PATTERN.exec(part)
  if (match === null) return null
  const first: number = Number(match[1])
  const last: number = match[2] === undefined ? first : Number(match[2])
  return first >= 1 && last >= first ? { first, last } : null
}
