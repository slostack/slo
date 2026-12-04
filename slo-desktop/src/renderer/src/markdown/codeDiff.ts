import '../styles/diff.css'
import { renderDiffCardHtml } from './diff/diffCardController'
import { diffFromUnified } from './diff/diffFromUnified'
import type { CodeHighlighter } from './highlighter/types'

/**
 * The ```diff fence and /diff result entry point (113.a.2.10 §4), now a thin layer over `markdown/diff/**` (114 §4).
 * The parser moved to `diffFromUnified`, the HTML to `renderDiffHtml`, and the Copy and layout memory to
 * `DiffCardController` and its registry. Kept so the fence dispatch and older imports have one stable name.
 */

export { MAX_DIFF_BYTES, MAX_DIFF_LINES } from './diff/diffDocument'
export { DiffCardController } from './diff/diffCardController'

export interface RenderCodeDiffOptions {
  readonly source: string
  /** The fence's second word (```diff ts). Used when the file path names no known language. */
  readonly defaultLanguage: string | null
  readonly highlighter: CodeHighlighter
  /** 114.a.6: the viewed session's worktree, for the file headers' editor buttons. */
  readonly worktreePath?: string | null
}

/**
 * Render a unified diff as one diff card.
 *
 * @returns {string} Sanitized card HTML; renderMarkdown sanitizes it again with the rest of the answer.
 */
export function renderCodeDiff({ source, defaultLanguage, highlighter, worktreePath = null }: RenderCodeDiffOptions): string {
  return renderDiffCardHtml({
    worktreePath,
    input: `fence\n${defaultLanguage ?? ''}\n${source}`,
    buildDocument: () => diffFromUnified({ source, defaultLanguageName: defaultLanguage }),
    highlighter
  })
}
