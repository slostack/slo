import { isPathLikelyInside } from '../../editor/isPathLikelyInside'
import type { FenceInfo, LineRange } from '../fenceInfo'
import { splitSourceLines } from '../highlighter/codeHighlighter'
import type { CodeHighlighter, HighlightedToken, HighlightOutcome, PlainReason } from '../highlighter/types'
import { FOLD_AFTER_LINES, defaultSnippetViewState, snippetViewAttributes, type SnippetViewState } from './snippetViewState'

/**
 * The snippet card (114 §3.4). The only place that builds card HTML. Pure and synchronous: it reads colours
 * with `highlightNow` and never starts a highlight (renderMarkdown queues one on a miss).
 *
 * The output uses classes and data attributes only, never `style=`, so the strict CSP holds. Every text and
 * attribute value is escaped here; renderMarkdown still passes the result through DOMPurify.
 *
 * Each line is one `.code-line` span that holds its own `\n` (none after a last line the source did not end),
 * so the code's `textContent` is exactly the source, and a folded line hides its line break with it.
 */

export interface RenderCodeSnippetOptions {
  readonly code: string
  readonly fenceInfo: FenceInfo
  /** False while the fence has no closing line yet. Open fences are plain and header-less. */
  readonly isClosed: boolean
  readonly highlighter: CodeHighlighter
  /** Toggles for the first paint. Defaults from `defaultSnippetViewState`. */
  readonly viewState?: SnippetViewState
  /**
   * 114.a.6: the viewed session's worktree (`projectPath`). A card whose file name likely lies inside it gets an
   * "Open in editor" button; null (no session viewed, the default) shows none.
   */
  readonly worktreePath?: string | null
}

const LIMIT_NOTE: string = 'Highlighting stops after 2,000 lines.'
const PENDING_ATTRIBUTE: string = 'data-highlight="pending"'

/**
 * Build one snippet card.
 *
 * @returns {string} Card HTML: a streaming card while the fence is open, else the full card with its header.
 */
export function renderCodeSnippetHtml({ code, fenceInfo, isClosed, highlighter, viewState, worktreePath = null }: RenderCodeSnippetOptions): string {
  if (!isClosed) return `<figure class="codecard codecard--streaming"><pre><code>${escapeHtml(code)}</code></pre></figure>`
  const lines: string[] = splitSourceLines({ code })
  const request = { code, languageName: fenceInfo.languageName } as const
  const outcome: HighlightOutcome | null = highlighter.highlightNow(request)
  const firstViewState: SnippetViewState = viewState ?? defaultSnippetViewState({ lineCount: lines.length })
  const attributes: Record<string, string> = {
    'data-snippet-key': highlighter.contentKeyOf(request),
    'data-fence-info': fenceInfo.text,
    ...snippetViewAttributes({ viewState: firstViewState, lineCount: lines.length }),
    ...(fenceInfo.fileName === null ? {} : { 'data-file-path': fenceInfo.fileName })
  }
  return [
    `<figure class="codecard codecard--snippet"${attributeHtml({ attributes })}${outcome === null ? ` ${PENDING_ATTRIBUTE}` : ''}>`,
    buildHeaderHtml({ fenceInfo, viewState: firstViewState, worktreePath }),
    `<pre><code class="code-lines">${buildLinesHtml({ lines, fenceInfo, outcome, endsWithLineBreak: code.endsWith('\n') })}</code></pre>`,
    buildNoteHtml({ outcome, languageName: fenceInfo.languageName }),
    lines.length > FOLD_AFTER_LINES
      ? `<button class="codecard__more" type="button" data-action="expand-snippet">Show all ${lines.length} lines</button>`
      : '',
    '</figure>',
    ''
  ].join('')
}

function buildHeaderHtml({
  fenceInfo,
  viewState,
  worktreePath
}: {
  readonly fenceInfo: FenceInfo
  readonly viewState: SnippetViewState
  readonly worktreePath: string | null
}): string {
  return [
    '<figcaption class="codecard__bar">',
    `<span class="lang">${escapeHtml(fenceInfo.languageName ?? '')}</span>`,
    fenceInfo.fileName === null ? '' : `<span class="codecard__file">${escapeHtml(fenceInfo.fileName)}</span>`,
    '<span class="codecard__actions">',
    `<button class="btn btn--ghost" type="button" data-action="toggle-lines" aria-pressed="${viewState.showLineNumbers}">Lines</button>`,
    `<button class="btn btn--ghost" type="button" data-action="toggle-wrap" aria-pressed="${viewState.wrapLines}">Wrap</button>`,
    '<button class="btn btn--ghost" type="button" data-action="copy">Copy</button>',
    openInEditorButtonHtml({ fenceInfo, worktreePath }),
    '</span>',
    '</figcaption>'
  ].join('')
}

// 114.a.6
/** "Open in editor" at the fence's start line, for a file name likely inside the viewed worktree; empty otherwise. */
function openInEditorButtonHtml({ fenceInfo, worktreePath }: { readonly fenceInfo: FenceInfo; readonly worktreePath: string | null }): string {
  const path: string | null = fenceInfo.fileName
  if (path === null || !isPathLikelyInside({ path, workdir: worktreePath })) return ''
  return `<button class="btn btn--ghost" type="button" data-action="open-in-editor" data-path="${escapeHtml(path)}" data-line="${fenceInfo.startLine}" data-mode="file">Open in editor ↗</button>`
}

function buildLinesHtml({
  lines,
  fenceInfo,
  outcome,
  endsWithLineBreak
}: {
  readonly lines: readonly string[]
  readonly fenceInfo: FenceInfo
  readonly outcome: HighlightOutcome | null
  readonly endsWithLineBreak: boolean
}): string {
  const tokenLines: readonly (readonly HighlightedToken[])[] = outcome?.kind === 'highlighted' ? outcome.lines : []
  return lines
    .map((text: string, index: number): string =>
      buildLineHtml({
        text,
        tokens: tokenLines[index] ?? null,
        lineNumber: index + 1,
        fenceInfo,
        hasLineBreak: index < lines.length - 1 || endsWithLineBreak
      })
    )
    .join('')
}

/** One `.code-line`: coloured tokens when it has them (a partial outcome colours only the first lines), else plain text. */
function buildLineHtml({
  text,
  tokens,
  lineNumber,
  fenceInfo,
  hasLineBreak
}: {
  readonly text: string
  readonly tokens: readonly HighlightedToken[] | null
  /** 1-based within the snippet. */
  readonly lineNumber: number
  readonly fenceInfo: FenceInfo
  readonly hasLineBreak: boolean
}): string {
  const className: string = isHighlightedLine({ lineNumber, ranges: fenceInfo.highlightedLines }) ? 'code-line code-line--hl' : 'code-line'
  const body: string = tokens === null ? escapeHtml(text) : buildTokensHtml({ tokens })
  return `<span class="${className}" data-n="${fenceInfo.startLine + lineNumber - 1}">${body}${hasLineBreak ? '\n' : ''}</span>`
}

function buildTokensHtml({ tokens }: { readonly tokens: readonly HighlightedToken[] }): string {
  return tokens
    .map((token: HighlightedToken): string =>
      token.className === null ? escapeHtml(token.text) : `<span class="${escapeHtml(token.className)}">${escapeHtml(token.text)}</span>`
    )
    .join('')
}

function isHighlightedLine({ lineNumber, ranges }: { readonly lineNumber: number; readonly ranges: readonly LineRange[] }): boolean {
  return ranges.some((range: LineRange): boolean => lineNumber >= range.first && lineNumber <= range.last)
}

/** The one-line note under the code: the limit was reached, or the grammar did not load. Empty otherwise. */
function buildNoteHtml({ outcome, languageName }: { readonly outcome: HighlightOutcome | null; readonly languageName: string | null }): string {
  const note: string | null = noteTextOf({ outcome, languageName })
  return note === null ? '' : `<p class="codecard__note">${escapeHtml(note)}</p>`
}

const NOTE_BY_PLAIN_REASON: Record<PlainReason, ((input: { readonly languageName: string }) => string) | null> = {
  unknown_language: null,
  grammar_unavailable: ({ languageName }): string => `Could not load the ${languageName} grammar; showing plain text.`,
  too_large: (): string => LIMIT_NOTE,
  tokenize_failed: null
}

function noteTextOf({ outcome, languageName }: { readonly outcome: HighlightOutcome | null; readonly languageName: string | null }): string | null {
  if (outcome === null) return null
  if (outcome.kind === 'highlighted') return outcome.isPartial ? LIMIT_NOTE : null
  return NOTE_BY_PLAIN_REASON[outcome.reason]?.({ languageName: languageName ?? '' }) ?? null
}

function attributeHtml({ attributes }: { readonly attributes: Readonly<Record<string, string>> }): string {
  return Object.entries(attributes)
    .map(([name, value]: [string, string]): string => ` ${name}="${escapeHtml(value)}"`)
    .join('')
}

const HTML_ESCAPES: Readonly<Record<string, string>> = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }

function escapeHtml(text: string): string {
  return text.replace(/[&<>"']/g, (character: string): string => HTML_ESCAPES[character])
}
