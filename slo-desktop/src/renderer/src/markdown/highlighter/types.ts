/**
 * Contract C1 (114 §3.3): the one highlighting module. Everything about the engine (today highlight.js, see
 * RESEARCH.md "114.a.1") stays behind `CodeHighlighter`; callers get lines of tokens with class names and never
 * see the engine. Output is theme-neutral (D1): colours come from CSS that follows `data-theme`, so a theme switch
 * never re-tokenises and the cache key is only language and content.
 */

/** What to colour. */
export interface HighlightRequest {
  readonly code: string
  /** The raw language word from the fence, such as `ts`. Resolved inside. Null when the fence has none. */
  readonly languageName: string | null
}

/** Why a snippet stays plain text. */
export type PlainReason = 'unknown_language' | 'grammar_unavailable' | 'too_large' | 'tokenize_failed'

/** Result of asking for colours. Never thrown: every failure is a `plain` outcome. */
export type HighlightOutcome =
  | {
      readonly kind: 'highlighted'
      readonly lines: HighlightedLines
      /** True when only the first lines are coloured (over `HighlightLimits`); `lines` then covers just those. */
      readonly isPartial: boolean
    }
  | { readonly kind: 'plain'; readonly reason: PlainReason }

/** One entry per source line (split on `\n`), each a run of tokens whose texts join to that line. */
export type HighlightedLines = readonly (readonly HighlightedToken[])[]

export interface HighlightedToken {
  readonly text: string
  /** Class to put on the token, such as `hljs-keyword`. Null for default-coloured text. */
  readonly className: string | null
}

/** Counters for tests and the performance budget. */
export interface HighlighterStats {
  /** How many times the engine tokenised a source. One per distinct closed block is the target (§2.4). */
  readonly tokenizeCalls: number
  readonly cacheHits: number
  readonly cacheMisses: number
}

/** Sent when a content key's colours have just been cached. */
export interface HighlightFilledEvent {
  /** The same key `contentKeyOf` returns; cards carry it as `data-snippet-key`. */
  readonly contentKey: string
}

/** Where tokenising stops. Over either limit the source is cut at a line boundary and the outcome is partial. */
export interface HighlightLimits {
  readonly maxLines: number
  /** UTF-8 bytes. */
  readonly maxBytes: number
}

/** The app's highlighter: synchronous reads from a cache, asynchronous fills (D2). */
export interface CodeHighlighter {
  /**
   * Return colours only when they are already known. Never loads, never waits.
   *
   * @returns {HighlightOutcome | null} The outcome, or null when a `highlight` call is still needed.
   */
  highlightNow(request: HighlightRequest): HighlightOutcome | null

  /**
   * Load the grammar if needed, tokenise, fill the cache and resolve to the outcome.
   * Calls for the same content key share one run. Never rejects: failures resolve to `plain`.
   */
  highlight(request: HighlightRequest): Promise<HighlightOutcome>

  /** Map a fence word or alias to a supported language id, or null. Pure. */
  resolveLanguage(input: { readonly languageName: string }): string | null

  /** The cache key of a request. Equal sources in the same language share it; cards use it as their key. */
  contentKeyOf(request: HighlightRequest): string

  /** Resolve when no `highlight` call is in flight. For tests and the CSP smoke script. */
  settled(): Promise<void>

  /** Counters since creation. */
  stats(): HighlighterStats

  /**
   * Listen for filled keys. Used by `HighlightRepaint`.
   *
   * @returns {() => void} Stops listening.
   */
  onFilled(listener: (event: HighlightFilledEvent) => void): () => void
}

/**
 * The third-party seam (114 §3.3). The production adapter is `HighlightJsAdapter`; a Shiki adapter would
 * implement the same port.
 */
export interface HighlightEngine {
  /** Language ids this engine can colour. */
  readonly supportedLanguages: ReadonlySet<string>
  /** Make one language ready. Resolves at once for a bundled language; rejects when a lazy chunk cannot load. */
  loadLanguage(input: { readonly languageId: string }): Promise<void>
  /** Tokenise source in an already loaded language. Synchronous. One entry per `\n`-separated line. */
  tokenize(input: { readonly code: string; readonly languageId: string }): readonly EngineLine[]
}

export interface EngineLine {
  readonly tokens: readonly HighlightedToken[]
}
