import type { LanguageFn } from 'highlight.js'
import hljs from 'highlight.js/lib/common'
import type { EngineLine, HighlightEngine, HighlightedToken } from './types'

/**
 * `HighlightJsAdapter` (114 §3.3 fallback): the production `HighlightEngine` since spike S1a sent slice 114.a.1 to
 * the fallback (RESEARCH.md "114.a.1"). It runs `highlight.js/lib/common`, reads the token tree back out of its
 * HTML, and uses its class names (`hljs-keyword`) as token classes; `tokens.css` colours them for both themes.
 * Grammars outside `lib/common` load lazily through literal `import()` calls, so Vite splits them into chunks.
 */

/** Loads one highlight.js grammar module. */
export type LanguageLoader = () => Promise<{ readonly default: LanguageFn }>

export interface HighlightJsEngineOptions {
  /** Lazily loaded grammars by language id. Defaults to {@link LAZY_LANGUAGE_LOADERS}; tests pass failing ones. */
  readonly lazyLoaders?: Readonly<Record<string, LanguageLoader>>
}

/** Language id → the highlight.js grammar name bundled in `lib/common`. */
const COMMON_GRAMMAR_BY_LANGUAGE: Readonly<Record<string, string>> = {
  typescript: 'typescript',
  tsx: 'typescript',
  javascript: 'javascript',
  jsx: 'javascript',
  python: 'python',
  go: 'go',
  rust: 'rust',
  java: 'java',
  kotlin: 'kotlin',
  swift: 'swift',
  c: 'c',
  cpp: 'cpp',
  csharp: 'csharp',
  ruby: 'ruby',
  php: 'php',
  sql: 'sql',
  bash: 'bash',
  yaml: 'yaml',
  toml: 'ini',
  json: 'json',
  jsonc: 'json',
  html: 'xml',
  xml: 'xml',
  css: 'css',
  scss: 'scss',
  markdown: 'markdown',
  makefile: 'makefile',
  lua: 'lua',
  diff: 'diff'
}

/** Grammars from the required list (114 §8.5) that `lib/common` lacks. Literal specifiers so Vite can split them. */
const LAZY_LANGUAGE_LOADERS: Readonly<Record<string, LanguageLoader>> = {
  dockerfile: (): ReturnType<LanguageLoader> => import('highlight.js/lib/languages/dockerfile'),
  elixir: (): ReturnType<LanguageLoader> => import('highlight.js/lib/languages/elixir')
}

/** One piece of highlight.js HTML: an opening span with its class, a closing span, or escaped text. */
const HTML_PIECE: RegExp = /<span class="([^"]*)">|<\/span>|([^<]+)/g
const ENTITY: RegExp = /&(amp|lt|gt|quot|#x27);/g
const CHARACTER_BY_ENTITY: Readonly<Record<string, string>> = { amp: '&', lt: '<', gt: '>', quot: '"', '#x27': "'" }

/**
 * Build the highlight.js engine.
 *
 * @param {HighlightJsEngineOptions} [options] - Lazy grammar loaders; the defaults are the production table.
 * @returns {HighlightEngine} An engine whose tokens carry highlight.js class names.
 */
export function createHighlightJsEngine({ lazyLoaders = LAZY_LANGUAGE_LOADERS }: HighlightJsEngineOptions = {}): HighlightEngine {
  return new HighlightJsAdapter({ lazyLoaders })
}

class HighlightJsAdapter implements HighlightEngine {
  readonly supportedLanguages: ReadonlySet<string>
  private readonly lazyLoaders: Readonly<Record<string, LanguageLoader>>
  /** Lazy grammars this adapter has registered. Kept per adapter: the highlight.js instance is shared. */
  private readonly loadedLazyLanguages: Set<string> = new Set<string>()

  constructor({ lazyLoaders }: { readonly lazyLoaders: Readonly<Record<string, LanguageLoader>> }) {
    this.lazyLoaders = lazyLoaders
    this.supportedLanguages = new Set([...Object.keys(COMMON_GRAMMAR_BY_LANGUAGE), ...Object.keys(lazyLoaders)])
  }

  /** Bundled grammars are ready at once; a lazy one is registered under its own id once its chunk loads. */
  async loadLanguage({ languageId }: { readonly languageId: string }): Promise<void> {
    const loader: LanguageLoader | undefined = this.lazyLoaders[languageId]
    if (loader === undefined || this.loadedLazyLanguages.has(languageId)) return
    const grammar: { readonly default: LanguageFn } = await loader()
    hljs.registerLanguage(languageId, grammar.default)
    this.loadedLazyLanguages.add(languageId)
  }

  tokenize({ code, languageId }: { readonly code: string; readonly languageId: string }): readonly EngineLine[] {
    const grammarName: string = COMMON_GRAMMAR_BY_LANGUAGE[languageId] ?? languageId
    const html: string = hljs.highlight(code, { language: grammarName, ignoreIllegals: true }).value
    return linesOfHighlightHtml({ html })
  }
}

/**
 * Turn highlight.js HTML into lines of tokens. Nested spans are flattened: a text takes the class of its innermost
 * span. A token that spans line breaks (a block comment) is split per line and keeps its class on every line.
 */
function linesOfHighlightHtml({ html }: { readonly html: string }): readonly EngineLine[] {
  const lines: HighlightedToken[][] = [[]]
  const classStack: string[] = []
  for (const piece of html.matchAll(HTML_PIECE)) {
    if (piece[1] !== undefined) classStack.push(piece[1])
    else if (piece[2] === undefined) classStack.pop()
    else appendText({ lines, text: unescapeHtml(piece[2]), className: classStack[classStack.length - 1] ?? null })
  }
  return lines.map((tokens: HighlightedToken[]): EngineLine => ({ tokens }))
}

function appendText({
  lines,
  text,
  className
}: {
  readonly lines: HighlightedToken[][]
  readonly text: string
  readonly className: string | null
}): void {
  text.split('\n').forEach((part: string, index: number): void => {
    if (index > 0) lines.push([])
    if (part !== '') lines[lines.length - 1].push({ text: part, className })
  })
}

function unescapeHtml(text: string): string {
  return text.replace(ENTITY, (_entity: string, name: string): string => CHARACTER_BY_ENTITY[name])
}
