import createDOMPurify, { type DOMPurify, type UponSanitizeAttributeHookEvent } from 'dompurify'
import MarkdownIt from 'markdown-it'
import type Token from 'markdown-it/lib/token.mjs'
import { renderCodeDiff } from './codeDiff'
import { parseFenceInfo, type FenceInfo } from './fenceInfo'
import { createCodeHighlighter } from './highlighter/codeHighlighter'
import { createHighlightJsEngine } from './highlighter/highlightJsAdapter'
import type { CodeHighlighter } from './highlighter/types'
import { renderCodeSnippetHtml } from './snippet/renderCodeSnippetHtml'
import { SourceRegistry } from './sourceRegistry'

/**
 * Markdown for assistant text (113.a.2.1 §7.3). Raw HTML in the source is escaped
 * (`html: false`); links may use only http, https and mailto; fenced code becomes a snippet card
 * (114 §3.4); the final HTML passes through DOMPurify. The caller inserts the
 * result with `innerHTML`, so every rule here must keep the output sanitized.
 *
 * A fence is one of three kinds (113.a.2.10 §2): code, mermaid (a diagram slot) or diff. A fence that
 * is still open, as while an answer streams, is always code.
 *
 * Rendering stays synchronous (114 D2): a closed code fence reads its colours from the highlighter's cache.
 * On a miss the card is plain and one `highlight` is queued; `HighlightRepaint` colours the card when it fills.
 */

/** The only URL schemes a rendered link or URI attribute may keep. */
const ALLOWED_URL_PATTERN: RegExp = /^(?:https?:|mailto:)/i

/**
 * The window's one highlighter (114 §3.3). One instance keeps one cache, so every view that colours code
 * shares the work. The engine is highlight.js: spike S1a sent slice 114.a.1 to the fallback (RESEARCH.md).
 */
export const markdownCodeHighlighter: CodeHighlighter = createCodeHighlighter({ engine: createHighlightJsEngine() })

export interface RenderMarkdownOptions {
  readonly source: string
  /** Colours code fences. Defaults to {@link markdownCodeHighlighter}; tests pass their own to read its counters. */
  readonly highlighter?: CodeHighlighter
}

/** Returns sanitized HTML for one block of assistant text. Never throws for untrusted input. */
export function renderMarkdown({ source, highlighter = markdownCodeHighlighter }: RenderMarkdownOptions): string {
  const environment: MarkdownEnvironment = { sourceLines: source.split(LINE_BREAK), highlighter }
  return sanitizeHtml({ html: markdown.render(source, environment) })
}

export interface RenderSnippetCardOptions {
  readonly code: string
  /** The fence info string, as a card keeps it in `data-fence-info`. */
  readonly info: string
  readonly highlighter: CodeHighlighter
}

/**
 * Build one closed snippet card, sanitized like all Markdown. `HighlightRepaint` uses it to swap a plain card
 * for a coloured one, so the swapped card passes the same DOMPurify configuration as the first.
 *
 * @returns {string} Sanitized card HTML.
 */
export function renderSnippetCardHtml({ code, info, highlighter }: RenderSnippetCardOptions): string {
  return sanitizeHtml({ html: renderCodeSnippetHtml({ code, fenceInfo: parseFenceInfo({ text: info }), isClosed: true, highlighter }) })
}

/** What the fence rule needs from one render: the source lines, to tell a closed fence from an open one, and the highlighter. */
interface MarkdownEnvironment {
  readonly sourceLines: readonly string[]
  readonly highlighter: CodeHighlighter
}

function sanitizeHtml({ html }: { readonly html: string }): string {
  // `target` is kept so a link click reaches the window-open handler in the main process.
  return markdownPurifier.sanitize(html, { ADD_ATTR: ['target'] })
}

/** markdown-it counts lines the same way: `\r\n`, `\r` and `\n` each end one line. */
const LINE_BREAK: RegExp = /\r\n|\r|\n/

/**
 * This module's own DOMPurify. Mermaid sanitizes its SVG with the default instance and adds hooks to it,
 * so sharing that instance would let each side's hooks rewrite the other's output.
 */
const markdownPurifier: DOMPurify = createDOMPurify(window)

/** Attributes whose value is a URL. Only these are restricted to the allowed schemes. */
const URL_ATTRIBUTE_NAMES: ReadonlySet<string> = new Set(['href', 'src'])

// A hook, not ALLOWED_URI_REGEXP: that option also tests every other attribute value
// (type, start, align...) and would strip them.
markdownPurifier.addHook('uponSanitizeAttribute', (_node: Element, data: UponSanitizeAttributeHookEvent): void => {
  if (URL_ATTRIBUTE_NAMES.has(data.attrName) && !ALLOWED_URL_PATTERN.test(data.attrValue.trim())) {
    data.keepAttr = false
  }
})

const markdown: MarkdownIt = createMarkdownRenderer()

function createMarkdownRenderer(): MarkdownIt {
  const renderer: MarkdownIt = new MarkdownIt({ html: false, linkify: true })
  // Rejects javascript:, data: and relative targets for links and images alike.
  renderer.validateLink = (url: string): boolean => ALLOWED_URL_PATTERN.test(url.trim())
  renderer.renderer.rules.table_open = (): string => '<table class="md-table">\n'
  renderer.renderer.rules.fence = (tokens, index, _options, environment: MarkdownEnvironment) => {
    const token: Token = tokens[index]
    const isClosed: boolean = isFenceClosed({ token, sourceLines: environment.sourceLines })
    return renderFence({ info: token.info, content: token.content, isClosed, highlighter: environment.highlighter })
  }
  renderer.renderer.rules.link_open = (tokens, index, options, _env, self) => {
    tokens[index].attrSet('target', '_blank')
    tokens[index].attrSet('rel', 'noopener noreferrer')
    return self.renderToken(tokens, index, options)
  }
  return renderer
}

/** Leading indentation and quote marks of a fence line inside a list item or a block quote. */
const CONTAINER_PREFIX: RegExp = /^[\s>]*/

/**
 * markdown-it ends an unclosed fence at the end of the text, so the token alone does not say whether the
 * fence was closed. It was when the last line of the token is a marker line at least as long as the opening one.
 */
function isFenceClosed({ token, sourceLines }: { readonly token: Token; readonly sourceLines: readonly string[] }): boolean {
  if (token.map === null) return false
  const lastLine: string = (sourceLines[token.map[1] - 1] ?? '').replace(CONTAINER_PREFIX, '').trimEnd()
  return lastLine.length >= token.markup.length && lastLine === token.markup[0].repeat(lastLine.length)
}

/** What a fenced block becomes (113.a.2.10 §2). Chosen once, from the info string and the body. */
export type FenceKind = 'code' | 'mermaid' | 'diff'

export interface FenceKindOptions {
  /** The whole info string after the opening backticks, such as `diff ts`. */
  readonly info: string
  readonly content: string
  /** False while the fence has no closing line yet, as in an answer that is still streaming. */
  readonly isClosed: boolean
}

/**
 * Mermaid is matched in any letter case. `diff` and `patch` are diffs only when the body has a
 * hunk header or a `+`/`-` line; any other body is an ordinary code card (A8).
 *
 * An open fence is always code. Its body grows with every streamed piece, and each new body would be
 * drawn as one more half-written diagram, or parsed and highlighted as one more diff view.
 */
export function fenceKindOf({ info, content, isClosed }: FenceKindOptions): FenceKind {
  if (!isClosed) return 'code'
  const language: string = languageOf({ info }).toLowerCase()
  if (language === 'mermaid') return 'mermaid'
  if (DIFF_FENCE_LANGUAGES.has(language) && looksLikeDiff({ content })) return 'diff'
  return 'code'
}

const DIFF_FENCE_LANGUAGES: ReadonlySet<string> = new Set(['diff', 'patch'])
const HUNK_HEADER_LINE: RegExp = /^@@ /m
const CHANGE_LINE: RegExp = /^[+-]/m

function looksLikeDiff({ content }: { readonly content: string }): boolean {
  return HUNK_HEADER_LINE.test(content) || CHANGE_LINE.test(content)
}

/** The attribute that carries a mermaid slot's key. The diagram renderer reads it with `diagramSourceFor`. */
export const DIAGRAM_KEY_ATTRIBUTE: string = 'data-diagram-key'

/** How many mermaid sources stay registered. The least recently used is dropped first. */
const DIAGRAM_SOURCE_LIMIT: number = 200

const diagramSources: SourceRegistry = new SourceRegistry({ capacity: DIAGRAM_SOURCE_LIMIT })

/** The mermaid source for a diagram key, or null when the key is unknown or its source was dropped. */
export function diagramSourceFor({ key }: { readonly key: string }): string | null {
  return diagramSources.sourceFor({ key })
}

/** The first word of a fence info string is the language; the rest is ignored. */
function languageOf({ info }: { readonly info: string }): string {
  return info.trim().split(/\s+/)[0]
}

/** The fence's second word (```diff ts). Null when there is none. */
function secondWordOf({ info }: { readonly info: string }): string | null {
  const words: string[] = info.trim().split(/\s+/)
  return words.length > 1 ? words[1] : null
}

interface FenceParts extends FenceKindOptions {
  readonly highlighter: CodeHighlighter
}

const FENCE_RENDERERS: Record<FenceKind, (parts: FenceParts) => string> = {
  code: ({ info, content, isClosed, highlighter }: FenceParts): string =>
    renderCodeCard({ code: content, fenceInfo: parseFenceInfo({ text: info }), isClosed, highlighter }),
  mermaid: ({ content, highlighter }: FenceParts): string => renderDiagramSlot({ source: content, highlighter }),
  diff: ({ info, content, highlighter }: FenceParts): string =>
    renderCodeDiff({ source: content, defaultLanguage: secondWordOf({ info }), highlighter })
}

function renderFence(parts: FenceParts): string {
  return FENCE_RENDERERS[fenceKindOf(parts)](parts)
}

/**
 * The slot the diagram renderer fills: an empty canvas plus the source as a normal code card, which
 * stays visible when the diagram cannot be drawn. The slot holds only the key (113.a.2.10 §3).
 */
function renderDiagramSlot({ source, highlighter }: { readonly source: string; readonly highlighter: CodeHighlighter }): string {
  const key: string = diagramSources.register({ source })
  return [
    `<figure class="diagram" ${DIAGRAM_KEY_ATTRIBUTE}="${key}">`,
    '<div class="diagram__canvas"></div>',
    '<div class="diagram__source">',
    renderCodeCard({ code: source, fenceInfo: parseFenceInfo({ text: 'mermaid' }), isClosed: true, highlighter }),
    '</div>',
    '</figure>',
    ''
  ].join('')
}

/**
 * A snippet card. A closed fence also asks for its colours: a cached key answers at once, and a missing one
 * joins or starts the key's single run, so each closed block is tokenised once however often it is rendered.
 */
function renderCodeCard({
  code,
  fenceInfo,
  isClosed,
  highlighter
}: {
  readonly code: string
  readonly fenceInfo: FenceInfo
  readonly isClosed: boolean
  readonly highlighter: CodeHighlighter
}): string {
  const html: string = renderCodeSnippetHtml({ code, fenceInfo, isClosed, highlighter })
  if (isClosed) void highlighter.highlight({ code, languageName: fenceInfo.languageName })
  return html
}
