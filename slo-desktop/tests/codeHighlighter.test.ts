import { afterEach, describe, expect, it, vi } from 'vitest'
import { createCodeHighlighter } from '../src/renderer/src/markdown/highlighter/codeHighlighter'
import { createHighlightJsEngine, type LanguageLoader } from '../src/renderer/src/markdown/highlighter/highlightJsAdapter'
import type { CodeHighlighter, HighlightedToken, HighlightOutcome } from '../src/renderer/src/markdown/highlighter/types'

/**
 * 114 §3.3, §2.4 with the real engine. Spike S1a sent the slice to the highlight.js fallback (RESEARCH.md
 * "114.a.1"), so these run the production `HighlightJsAdapter`, not a fake.
 */

function realHighlighter(): CodeHighlighter {
  return createCodeHighlighter({ engine: createHighlightJsEngine() })
}

function linesOf(outcome: HighlightOutcome): readonly (readonly HighlightedToken[])[] {
  if (outcome.kind !== 'highlighted') throw new Error(`expected colours, got plain/${outcome.reason}`)
  return outcome.lines
}

function distinctClassesOf(outcome: HighlightOutcome): Set<string> {
  return new Set(
    linesOf(outcome)
      .flat()
      .map((token: HighlightedToken): string | null => token.className)
      .filter((className: string | null): className is string => className !== null)
  )
}

afterEach(() => {
  vi.restoreAllMocks()
})

describe('CodeHighlighter colours (114 §3.3)', () => {
  it('gives a TypeScript keyword a token class', async () => {
    const outcome: HighlightOutcome = await realHighlighter().highlight({ code: 'export const a = 1', languageName: 'typescript' })

    expect(linesOf(outcome)[0][0]).toEqual({ text: 'export', className: 'hljs-keyword' })
  })

  it.each<{ readonly languageName: string; readonly code: string }>([
    { languageName: 'python', code: 'def run(x):\n    return "a" + str(x)  # note' },
    { languageName: 'go', code: 'func main() {\n\tfmt.Println("hi", 1)\n}' },
    { languageName: 'rust', code: 'fn main() {\n    let x: u32 = 1; // c\n}' },
    { languageName: 'bash', code: 'if [ -f "$FILE" ]; then echo "yes"; fi # c' },
    { languageName: 'json', code: '{"name": "slo", "count": 2, "ok": true}' },
    { languageName: 'yaml', code: 'name: slo\ncount: 2 # c\nlist:\n  - "a"' },
    { languageName: 'sql', code: "SELECT name FROM users WHERE id = 1 AND tag = 'a';" },
    { languageName: 'html', code: '<div class="a"><!-- c --><b>x</b></div>' },
    { languageName: 'css', code: '.card { color: #fff; margin: 4px; } /* c */' },
    { languageName: 'markdown', code: '# Title\n\nSome *text* and `code` and [link](https://x.y).' },
    { languageName: 'dockerfile', code: 'FROM node:20\nRUN npm ci\nCMD ["node", "a.js"]' }
  ])('gives $languageName at least two distinct token classes', async ({ languageName, code }) => {
    const outcome: HighlightOutcome = await realHighlighter().highlight({ code, languageName })

    expect(distinctClassesOf(outcome).size).toBeGreaterThanOrEqual(2)
  })

  it('returns plain unknown_language when no grammar exists for the language', async () => {
    const highlighter: CodeHighlighter = realHighlighter()

    expect(await highlighter.highlight({ code: 'x', languageName: 'no-such-language' })).toEqual({ kind: 'plain', reason: 'unknown_language' })
    expect(await highlighter.highlight({ code: 'x', languageName: null })).toEqual({ kind: 'plain', reason: 'unknown_language' })
  })

  it('resolves the ts alias to the typescript grammar and gives both the same colours', async () => {
    const highlighter: CodeHighlighter = realHighlighter()

    expect(highlighter.resolveLanguage({ languageName: 'ts' })).toBe('typescript')
    expect(await highlighter.highlight({ code: 'let a = 1', languageName: 'ts' })).toEqual(
      await highlighter.highlight({ code: 'let a = 1', languageName: 'typescript' })
    )
  })

  it('keeps one class on every line of a multi-line block comment', async () => {
    const outcome: HighlightOutcome = await realHighlighter().highlight({ code: '/* one\ntwo\nthree */\nlet a = 1', languageName: 'ts' })

    const commentLines: readonly (readonly HighlightedToken[])[] = linesOf(outcome).slice(0, 3)
    expect(commentLines.map((line: readonly HighlightedToken[]): string | null => line[0].className)).toEqual([
      'hljs-comment',
      'hljs-comment',
      'hljs-comment'
    ])
    expect(commentLines.map((line: readonly HighlightedToken[]): string => line.map((token: HighlightedToken): string => token.text).join(''))).toEqual([
      '/* one',
      'two',
      'three */'
    ])
  })

  it('colours only the first 2,000 lines and marks the outcome partial when the source has 2,001 lines', async () => {
    const code: string = Array.from({ length: 2_001 }, (_unused: unknown, index: number): string => `let v${index} = ${index}`).join('\n')

    const outcome: HighlightOutcome = await realHighlighter().highlight({ code, languageName: 'ts' })

    expect(outcome.kind === 'highlighted' && outcome.isPartial).toBe(true)
    expect(linesOf(outcome)).toHaveLength(2_000)
  })
})

describe('CodeHighlighter cache and runs (114 §2.4)', () => {
  it('does not tokenise again when the same source is highlighted a second time', async () => {
    const highlighter: CodeHighlighter = realHighlighter()
    await highlighter.highlight({ code: 'let a = 1', languageName: 'ts' })

    await highlighter.highlight({ code: 'let a = 1', languageName: 'ts' })

    expect(highlighter.stats().tokenizeCalls).toBe(1)
  })

  it('returns null from highlightNow before a fill and the outcome after it', async () => {
    const highlighter: CodeHighlighter = realHighlighter()
    const request = { code: 'let a = 1', languageName: 'ts' } as const

    expect(highlighter.highlightNow(request)).toBeNull()
    const filled: HighlightOutcome = await highlighter.highlight(request)

    expect(highlighter.highlightNow(request)).toEqual(filled)
  })

  it('answers highlightNow at once with plain text when the language is unknown', () => {
    expect(realHighlighter().highlightNow({ code: 'x', languageName: 'no-such-language' })).toEqual({ kind: 'plain', reason: 'unknown_language' })
  })

  it('tokenises once when two calls for the same source run in parallel', async () => {
    const highlighter: CodeHighlighter = realHighlighter()

    await Promise.all([
      highlighter.highlight({ code: 'let a = 1', languageName: 'ts' }),
      highlighter.highlight({ code: 'let a = 1', languageName: 'ts' })
    ])

    expect(highlighter.stats().tokenizeCalls).toBe(1)
  })

  it('tells listeners once that a key was filled', async () => {
    const highlighter: CodeHighlighter = realHighlighter()
    const filledKeys: string[] = []
    highlighter.onFilled(({ contentKey }) => void filledKeys.push(contentKey))
    const request = { code: 'let a = 1', languageName: 'ts' } as const

    await Promise.all([highlighter.highlight(request), highlighter.highlight(request)])
    await highlighter.highlight(request)

    expect(filledKeys).toEqual([highlighter.contentKeyOf(request)])
  })

  it('resolves settled only after every queued highlight finished', async () => {
    const highlighter: CodeHighlighter = realHighlighter()
    void highlighter.highlight({ code: 'FROM node:20', languageName: 'dockerfile' })

    await highlighter.settled()

    expect(highlighter.highlightNow({ code: 'FROM node:20', languageName: 'dockerfile' })?.kind).toBe('highlighted')
  })

  it('returns plain grammar_unavailable when the grammar chunk fails to load, and a later block retries', async () => {
    vi.spyOn(console, 'warn').mockImplementation((): void => undefined)
    let attempts: number = 0
    const realLoader: LanguageLoader = (): ReturnType<LanguageLoader> => import('highlight.js/lib/languages/dockerfile')
    const flakyLoader: LanguageLoader = (): ReturnType<LanguageLoader> => {
      attempts += 1
      return attempts === 1 ? Promise.reject(new Error('chunk missing')) : realLoader()
    }
    const highlighter: CodeHighlighter = createCodeHighlighter({ engine: createHighlightJsEngine({ lazyLoaders: { dockerfile: flakyLoader } }) })

    const failed: HighlightOutcome = await highlighter.highlight({ code: 'FROM a', languageName: 'dockerfile' })
    const retried: HighlightOutcome = await highlighter.highlight({ code: 'FROM b', languageName: 'dockerfile' })

    expect(failed).toEqual({ kind: 'plain', reason: 'grammar_unavailable' })
    expect(retried.kind).toBe('highlighted')
    expect(console.warn).toHaveBeenCalledWith('[slo-desktop] grammar load failed', { language: 'dockerfile' })
  })

  it('gives each source its own outcome when two sources share a hash', async () => {
    const highlighter: CodeHighlighter = createCodeHighlighter({ engine: createHighlightJsEngine(), hashText: (): string => 'same' })
    const first = { code: 'let first = 1', languageName: 'ts' } as const
    const second = { code: 'let other = 2', languageName: 'ts' } as const

    const firstText: string = linesOf(await highlighter.highlight(first))[0].map((token: HighlightedToken): string => token.text).join('')
    const secondText: string = linesOf(await highlighter.highlight(second))[0].map((token: HighlightedToken): string => token.text).join('')

    expect(firstText).toBe('let first = 1')
    expect(secondText).toBe('let other = 2')
    expect(highlighter.highlightNow(first)).toBeNull()
  })
})
