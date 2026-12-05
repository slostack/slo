import { HighlightCache, cyrb53 } from './highlightCache'
import type {
  CodeHighlighter,
  EngineLine,
  HighlightEngine,
  HighlightFilledEvent,
  HighlightLimits,
  HighlightOutcome,
  HighlightRequest,
  HighlighterStats
} from './types'

/**
 * The app's `CodeHighlighter` (114 §3.3, §2.4). A highlight runs `cache → in-flight run → load grammar →
 * tokenise → cache → tell listeners`; any failure becomes a `plain` outcome, so no caller ever sees a rejection.
 */

export interface CreateCodeHighlighterOptions {
  readonly engine: HighlightEngine
  readonly limits?: HighlightLimits
  /** Hashes source text for the content key. Tests inject a colliding one; production uses cyrb53. */
  readonly hashText?: (text: string) => string
}

/** 114 §3.3 defaults: 2,000 lines and 512 KiB. */
export const DEFAULT_HIGHLIGHT_LIMITS: HighlightLimits = { maxLines: 2_000, maxBytes: 524_288 }

const CACHE_MAX_ENTRIES: number = 400
const CACHE_MAX_SOURCE_BYTES: number = 8 * 1024 * 1024
/** The first load and one retry by a later block (114 §3.7). */
const MAX_GRAMMAR_LOAD_ATTEMPTS: number = 2
/** The content key's language part when the language is unknown. */
const PLAIN_LANGUAGE_KEY: string = 'text'

/** Fence words that are not language ids themselves (114 §3.2). */
const LANGUAGE_ALIASES: Readonly<Record<string, string>> = {
  ts: 'typescript',
  js: 'javascript',
  py: 'python',
  rs: 'rust',
  golang: 'go',
  sh: 'bash',
  shell: 'bash',
  zsh: 'bash',
  yml: 'yaml',
  md: 'markdown',
  make: 'makefile',
  tf: 'terraform',
  'c++': 'cpp',
  cs: 'csharp',
  rb: 'ruby',
  kt: 'kotlin'
}

const UNKNOWN_LANGUAGE: HighlightOutcome = { kind: 'plain', reason: 'unknown_language' }
const GRAMMAR_UNAVAILABLE: HighlightOutcome = { kind: 'plain', reason: 'grammar_unavailable' }
const TOO_LARGE: HighlightOutcome = { kind: 'plain', reason: 'too_large' }
const TOKENIZE_FAILED: HighlightOutcome = { kind: 'plain', reason: 'tokenize_failed' }
const UTF8_ENCODER: TextEncoder = new TextEncoder()

/**
 * Build a highlighter over one engine.
 *
 * @param {HighlightEngine} options.engine - The third-party adapter that loads grammars and tokenises.
 * @param {HighlightLimits} [options.limits] - Where tokenising stops. Defaults to {@link DEFAULT_HIGHLIGHT_LIMITS}.
 * @returns {CodeHighlighter} A highlighter with its own cache and counters.
 */
export function createCodeHighlighter({
  engine,
  limits = DEFAULT_HIGHLIGHT_LIMITS,
  hashText = cyrb53
}: CreateCodeHighlighterOptions): CodeHighlighter {
  return new CachedCodeHighlighter({ engine, limits, hashText })
}

/**
 * The lines of a source as a snippet shows them: split on `\n`, where a final `\n` ends the last line instead
 * of starting an empty one. Tokenised lines are indexed the same way.
 */
export function splitSourceLines({ code }: { readonly code: string }): string[] {
  const lines: string[] = code.split('\n')
  if (lines.length > 1 && lines[lines.length - 1] === '') lines.pop()
  return lines
}

class CachedCodeHighlighter implements CodeHighlighter {
  private readonly engine: HighlightEngine
  private readonly limits: HighlightLimits
  private readonly hashText: (text: string) => string
  private readonly cache: HighlightCache = new HighlightCache({ maxEntries: CACHE_MAX_ENTRIES, maxSourceBytes: CACHE_MAX_SOURCE_BYTES })
  /** One run per content key while it is in flight. */
  private readonly runByKey: Map<string, Promise<HighlightOutcome>> = new Map<string, Promise<HighlightOutcome>>()
  /** One load per language, shared by every run; resolves false when the grammar could not load. */
  private readonly loadByLanguage: Map<string, Promise<boolean>> = new Map<string, Promise<boolean>>()
  private readonly failedLoadsByLanguage: Map<string, number> = new Map<string, number>()
  private readonly listeners: Set<(event: HighlightFilledEvent) => void> = new Set()
  private tokenizeCalls: number = 0
  private cacheHits: number = 0
  private cacheMisses: number = 0

  constructor({
    engine,
    limits,
    hashText
  }: {
    readonly engine: HighlightEngine
    readonly limits: HighlightLimits
    readonly hashText: (text: string) => string
  }) {
    this.engine = engine
    this.limits = limits
    this.hashText = hashText
  }

  highlightNow({ code, languageName }: HighlightRequest): HighlightOutcome | null {
    const languageId: string | null = this.languageIdOf({ languageName })
    if (languageId === null) return UNKNOWN_LANGUAGE
    return this.cachedOutcome({ code, languageId })
  }

  highlight({ code, languageName }: HighlightRequest): Promise<HighlightOutcome> {
    const languageId: string | null = this.languageIdOf({ languageName })
    if (languageId === null) return Promise.resolve(UNKNOWN_LANGUAGE)
    const cached: HighlightOutcome | null = this.cachedOutcome({ code, languageId })
    if (cached !== null) return Promise.resolve(cached)
    const key: string = this.keyOf({ code, languageId })
    const run: Promise<HighlightOutcome> = this.runByKey.get(key) ?? this.startRun({ key, code, languageId })
    return run
  }

  resolveLanguage({ languageName }: { readonly languageName: string }): string | null {
    const lowerName: string = languageName.toLowerCase()
    const languageId: string = LANGUAGE_ALIASES[lowerName] ?? lowerName
    return this.engine.supportedLanguages.has(languageId) ? languageId : null
  }

  contentKeyOf({ code, languageName }: HighlightRequest): string {
    return this.keyOf({ code, languageId: this.languageIdOf({ languageName }) ?? PLAIN_LANGUAGE_KEY })
  }

  async settled(): Promise<void> {
    while (this.runByKey.size > 0) await Promise.allSettled([...this.runByKey.values()])
  }

  stats(): HighlighterStats {
    return { tokenizeCalls: this.tokenizeCalls, cacheHits: this.cacheHits, cacheMisses: this.cacheMisses }
  }

  onFilled(listener: (event: HighlightFilledEvent) => void): () => void {
    this.listeners.add(listener)
    return (): void => void this.listeners.delete(listener)
  }

  private languageIdOf({ languageName }: { readonly languageName: string | null }): string | null {
    return languageName === null ? null : this.resolveLanguage({ languageName })
  }

  private keyOf({ code, languageId }: { readonly code: string; readonly languageId: string }): string {
    return `${languageId}:${this.hashText(code)}:${code.length}`
  }

  private cachedOutcome({ code, languageId }: { readonly code: string; readonly languageId: string }): HighlightOutcome | null {
    const outcome: HighlightOutcome | null = this.cache.getOutcome({ key: this.keyOf({ code, languageId }), code })
    if (outcome === null) this.cacheMisses += 1
    else this.cacheHits += 1
    return outcome
  }

  private startRun({ key, code, languageId }: { readonly key: string; readonly code: string; readonly languageId: string }): Promise<HighlightOutcome> {
    const run: Promise<HighlightOutcome> = this.fillCache({ key, code, languageId }).finally((): void => void this.runByKey.delete(key))
    this.runByKey.set(key, run)
    return run
  }

  private async fillCache({ key, code, languageId }: { readonly key: string; readonly code: string; readonly languageId: string }): Promise<HighlightOutcome> {
    const isLoaded: boolean = await this.loadLanguage({ languageId })
    const outcome: HighlightOutcome = isLoaded ? this.tokenizeWithinLimits({ code, languageId }) : GRAMMAR_UNAVAILABLE
    this.cache.saveOutcome({ key, code, outcome })
    for (const listener of this.listeners) listener({ contentKey: key })
    return outcome
  }

  private loadLanguage({ languageId }: { readonly languageId: string }): Promise<boolean> {
    const existing: Promise<boolean> | undefined = this.loadByLanguage.get(languageId)
    if (existing !== undefined) return existing
    const load: Promise<boolean> = this.engine.loadLanguage({ languageId }).then(
      (): boolean => true,
      (): boolean => this.recordFailedLoad({ languageId })
    )
    this.loadByLanguage.set(languageId, load)
    return load
  }

  /** Warns once per language, and forgets the failed load so the next block retries, up to the attempt limit. */
  private recordFailedLoad({ languageId }: { readonly languageId: string }): false {
    const attempts: number = (this.failedLoadsByLanguage.get(languageId) ?? 0) + 1
    this.failedLoadsByLanguage.set(languageId, attempts)
    if (attempts === 1) console.warn('[slo-desktop] grammar load failed', { language: languageId })
    if (attempts < MAX_GRAMMAR_LOAD_ATTEMPTS) this.loadByLanguage.delete(languageId)
    return false
  }

  private tokenizeWithinLimits({ code, languageId }: { readonly code: string; readonly languageId: string }): HighlightOutcome {
    const cut: SourceCut | null = cutAtLimits({ code, limits: this.limits })
    if (cut === null) return TOO_LARGE
    try {
      this.tokenizeCalls += 1
      const lines: readonly EngineLine[] = this.engine.tokenize({ code: cut.code, languageId })
      return { kind: 'highlighted', lines: lines.map((line: EngineLine) => line.tokens), isPartial: cut.isPartial }
    } catch {
      return TOKENIZE_FAILED
    }
  }
}

interface SourceCut {
  readonly code: string
  /** True when lines were left out. */
  readonly isPartial: boolean
}

/** The longest run of whole leading lines within both limits. Null when not even the first line fits. */
function cutAtLimits({ code, limits }: { readonly code: string; readonly limits: HighlightLimits }): SourceCut | null {
  const lines: string[] = splitSourceLines({ code })
  let keptLines: number = 0
  let keptBytes: number = 0
  for (const line of lines) {
    const lineBytes: number = UTF8_ENCODER.encode(line).length + (keptLines > 0 ? 1 : 0)
    if (keptLines === limits.maxLines || keptBytes + lineBytes > limits.maxBytes) break
    keptLines += 1
    keptBytes += lineBytes
  }
  if (keptLines === 0) return null
  if (keptLines === lines.length) return { code, isPartial: false }
  return { code: lines.slice(0, keptLines).join('\n'), isPartial: true }
}
