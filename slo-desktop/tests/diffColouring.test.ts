import { describe, expect, it } from 'vitest'
import { colourDiffFile, type ColouredLine, type DiffColouring } from '../src/renderer/src/markdown/diff/diffColouring'
import type { DiffFile, DiffLine } from '../src/renderer/src/markdown/diff/diffDocument'
import { diffFromTexts } from '../src/renderer/src/markdown/diff/diffFromTexts'
import { diffFromToolChange } from '../src/renderer/src/markdown/diff/diffFromToolChange'
import { diffFromUnified } from '../src/renderer/src/markdown/diff/diffFromUnified'
import { createCodeHighlighter } from '../src/renderer/src/markdown/highlighter/codeHighlighter'
import { createHighlightJsEngine } from '../src/renderer/src/markdown/highlighter/highlightJsAdapter'
import type { CodeHighlighter, HighlightRequest } from '../src/renderer/src/markdown/highlighter/types'

/** 114 §4.3: colours come from whole blocks split into lines, so a comment keeps its colour on every line. */

function freshHighlighter(): CodeHighlighter {
  return createCodeHighlighter({ engine: createHighlightJsEngine() })
}

/** Colour a file after its blocks are cached, as a card does when its colours arrive. */
async function colourWhenReady({ file, highlighter }: { readonly file: DiffFile; readonly highlighter: CodeHighlighter }): Promise<DiffColouring> {
  const first: DiffColouring = colourDiffFile({ file, highlighter })
  await Promise.all(first.pendingRequests.map((request: HighlightRequest) => highlighter.highlight(request)))
  return colourDiffFile({ file, highlighter })
}

function linesOf({ file }: { readonly file: DiffFile }): DiffLine[] {
  return file.hunks.flatMap((hunk) => [...hunk.lines])
}

/** The classes of the tokens that hold some non-space text on a line. */
function classesOf({ coloured }: { readonly coloured: ColouredLine }): Array<string | null> {
  return coloured.tokens.filter((token) => token.text.trim() !== '').map((token) => token.className)
}

const COMMENT_LINES: string[] = ['/*', ...Array.from({ length: 8 }, (_: unknown, index: number): string => ` * note ${index + 1}`), ' */']

describe('colourDiffFile', () => {
  it('WHEN a 10-line block comment changes inside THEN every comment line is comment-coloured on both sides', async () => {
    const oldText: string = [...COMMENT_LINES, 'const a = 1', ''].join('\n')
    const newText: string = oldText.replace(' * note 4', ' * note four')
    const file: DiffFile = diffFromTexts({ path: 'a.ts', oldText, newText }).files[0]

    const colouring: DiffColouring = await colourWhenReady({ file, highlighter: freshHighlighter() })

    const commentLines: DiffLine[] = linesOf({ file }).filter((line: DiffLine): boolean => line.text.includes('*'))
    expect(commentLines.map((line: DiffLine) => line.kind)).toContain('del')
    expect(commentLines.map((line: DiffLine) => line.kind)).toContain('add')
    for (const line of commentLines) expect(classesOf({ coloured: colouring.lineOf({ line }) })).toEqual(['hljs-comment'])
  })

  it('WHEN a unified hunk holds a block comment THEN the lines inside it are comment-coloured, not code', async () => {
    const body: string[] = ['@@ -1,10 +1,10 @@', ...COMMENT_LINES.flatMap((line: string): string[] => (line === ' * note 4' ? ['- * note 4', '+ * note four'] : [' ' + line]))]
    const file: DiffFile = diffFromUnified({ source: ['--- a/a.ts', '+++ b/a.ts', ...body].join('\n'), defaultLanguageName: null }).files[0]

    const colouring: DiffColouring = await colourWhenReady({ file, highlighter: freshHighlighter() })

    const inside: DiffLine[] = linesOf({ file }).filter((line: DiffLine): boolean => line.text.includes('note'))
    expect(inside).toHaveLength(9)
    for (const line of inside) expect(classesOf({ coloured: colouring.lineOf({ line }) })).toEqual(['hljs-comment'])
  })

  it('WHEN an edit fragment holds a whole comment THEN the comment stays coloured in the fragment', async () => {
    const file: DiffFile = diffFromToolChange({
      change: { operation: 'edit', path: 'a.ts', edits: [{ oldText: COMMENT_LINES.join('\n'), newText: COMMENT_LINES.join('\n').replace('note 2', 'note two') }] }
    }).files[0]

    const colouring: DiffColouring = await colourWhenReady({ file, highlighter: freshHighlighter() })

    const middle: DiffLine[] = linesOf({ file }).filter((line: DiffLine): boolean => line.text.startsWith(' * note'))
    for (const line of middle) expect(classesOf({ coloured: colouring.lineOf({ line }) })).toEqual(['hljs-comment'])
  })

  it('WHEN a removed and an added line differ by a word THEN the marks cover that word and the tokens keep their classes', async () => {
    const file: DiffFile = diffFromUnified({ source: ['--- a/a.ts', '+++ b/a.ts', '@@ -1 +1 @@', '-const value = 1', '+const value = 42'].join('\n'), defaultLanguageName: null }).files[0]

    const colouring: DiffColouring = await colourWhenReady({ file, highlighter: freshHighlighter() })

    const [removed, added]: DiffLine[] = linesOf({ file })
    expect(colouring.lineOf({ line: removed }).marks).toEqual([{ start: 14, end: 15 }])
    expect(colouring.lineOf({ line: added }).marks).toEqual([{ start: 14, end: 16 }])
    expect(colouring.lineOf({ line: added }).tokens.map((token) => token.className)).toContain('hljs-number')
  })

  it('WHEN the colours are not cached yet THEN the lines are plain and the missing blocks are asked for', () => {
    const file: DiffFile = diffFromToolChange({ change: { operation: 'write', path: 'a.py', content: 'def run():\n    pass\n' } }).files[0]

    const colouring: DiffColouring = colourDiffFile({ file, highlighter: freshHighlighter() })

    expect(colouring.pendingRequests).toEqual([{ code: 'def run():\n    pass\n', languageName: 'python' }])
    expect(colouring.lineOf({ line: linesOf({ file })[0] }).tokens).toEqual([{ text: 'def run():', className: null }])
  })

  it('WHEN the language is unknown THEN the lines are plain and nothing is asked for', () => {
    const file: DiffFile = diffFromToolChange({ change: { operation: 'write', path: 'notes.zzz', content: 'plain words\n' } }).files[0]

    const colouring: DiffColouring = colourDiffFile({ file, highlighter: freshHighlighter() })

    expect(colouring.pendingRequests).toEqual([])
    expect(colouring.lineOf({ line: linesOf({ file })[0] }).tokens).toEqual([{ text: 'plain words', className: null }])
  })
})
