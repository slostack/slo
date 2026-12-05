// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'
import { DiffCardController, renderCodeDiff } from '../src/renderer/src/markdown/codeDiff'
import { renderDiffCardHtml } from '../src/renderer/src/markdown/diff/diffCardController'
import { DiffDocumentRegistry } from '../src/renderer/src/markdown/diff/diffDocumentRegistry'
import { diffFromTexts } from '../src/renderer/src/markdown/diff/diffFromTexts'
import { diffFromUnified } from '../src/renderer/src/markdown/diff/diffFromUnified'
import { DiffViewStateStore } from '../src/renderer/src/markdown/diff/diffViewState'
import { markdownCodeHighlighter, renderMarkdown } from '../src/renderer/src/markdown/renderMarkdown'

/**
 * Renders a diff body as one fenced block through renderMarkdown, so the assertions read the
 * DOMPurify-sanitized DOM an answer produces (113.a.2.10 §4, §5).
 */
function renderDiffFence({ info = 'diff', body, worktreePath = null }: { readonly info?: string; readonly body: string; readonly worktreePath?: string | null }): HTMLElement {
  const container: HTMLDivElement = document.createElement('div')
  container.className = 'md-test-root'
  container.innerHTML = renderMarkdown({ source: '```' + info + '\n' + body + '\n```\n', worktreePath })
  return container
}

/**
 * Run one step with the controller a chat would own for these cards, then stop it listening. A button of a card
 * that was replaced since has no root any more; its card still names the diff, so the step still applies.
 */
function withCards<TResult>({ root, step }: { readonly root: Element | null; readonly step: (cards: DiffCardController) => TResult }): TResult {
  const cards: DiffCardController = new DiffCardController({ root: root ?? document.createElement('div'), highlighter: markdownCodeHighlighter })
  try {
    return step(cards)
  } finally {
    cards.dispose()
  }
}

/** Show a file of a card in the layout of the pressed segment button, as a click on it does. */
function switchDiffLayout({ button }: { readonly button: HTMLElement }): void {
  withCards({ root: button.closest('.md-test-root'), step: (cards) => cards.switchLayout({ button }) })
}

/** The Unified or Split button of the first file section under the element. */
function layoutButtonOf({ container, layout }: { readonly container: Element; readonly layout: 'unified' | 'split' }): HTMLButtonElement {
  return container.querySelector<HTMLButtonElement>(`button[data-action="diff-layout"][data-layout="${layout}"]`)!
}

/** `aria-pressed` of the first file's two layout buttons. */
function pressedLayoutsOf({ container }: { readonly container: Element }): { readonly unified: string | null; readonly split: string | null } {
  return {
    unified: layoutButtonOf({ container, layout: 'unified' }).getAttribute('aria-pressed'),
    split: layoutButtonOf({ container, layout: 'split' }).getAttribute('aria-pressed')
  }
}

/** Put every card under the root back in the view the user chose, as the chat does after a rebuild. */
function restoreDiffLayouts({ root }: { readonly root: HTMLElement }): void {
  withCards({ root, step: (cards) => cards.restore() })
}

/** The text Copy would put on the clipboard. */
function rawDiffFor({ button }: { readonly button: HTMLElement }): string | null {
  return withCards({ root: button.closest('.md-test-root'), step: (cards) => cards.unifiedTextOf({ element: button }) })
}

/** Render, wait for the colours, and render again: the second render reads the filled cache. */
async function renderColouredDiffFence({ info = 'diff', body }: { readonly info?: string; readonly body: string }): Promise<HTMLElement> {
  renderDiffFence({ info, body })
  await markdownCodeHighlighter.settled()
  return renderDiffFence({ info, body })
}

function sectionsOf({ container }: { readonly container: HTMLElement }): HTMLElement[] {
  return Array.from(container.querySelectorAll<HTMLElement>('section.diff-file'))
}

function unifiedRowsOf({ section }: { readonly section: HTMLElement }): HTMLTableRowElement[] {
  return Array.from(section.querySelectorAll<HTMLTableRowElement>('tbody.diff-rows--unified tr.diff-line:not(.diff-line--hunk)'))
}

function splitRowsOf({ section }: { readonly section: HTMLElement }): HTMLTableRowElement[] {
  return Array.from(section.querySelectorAll<HTMLTableRowElement>('tbody.diff-rows--split tr.diff-line:not(.diff-line--hunk)'))
}

/** The text of each cell, in column order: old number, new number, sign, code for the unified view. */
function cellTextsOf({ row }: { readonly row: HTMLTableRowElement }): string[] {
  return Array.from(row.cells, (cell: HTMLTableCellElement): string => cell.textContent ?? '')
}

function copyButtonOf({ container }: { readonly container: HTMLElement }): HTMLButtonElement {
  return container.querySelector<HTMLButtonElement>('button[data-action="copy-diff"]')!
}

const APP_DIFF: string = [
  'diff --git a/src/app.ts b/src/app.ts',
  'index 1111111..2222222 100644',
  '--- a/src/app.ts',
  '+++ b/src/app.ts',
  '@@ -1,3 +1,3 @@',
  ' const keep = 1',
  '-const value = 1',
  '+const value = 42',
  ' export {}'
].join('\n')

/** Lines that carry markup, an event handler and a script; every one must stay text. */
const HOSTILE_DIFF: string = [
  'diff --git a/notes.txt b/notes.txt',
  '--- a/notes.txt',
  '+++ b/notes.txt',
  '@@ -0,0 +1,2 @@',
  '+<img src=x onerror=alert(1)>',
  '+<script>alert(1)</script>'
].join('\n')

const HOSTILE_PATH_DIFF: string = [
  'diff --git a/"><img src=x onerror=alert(1)>.ts b/"><img src=x onerror=alert(1)>.ts',
  '--- a/"><img src=x onerror=alert(1)>.ts',
  '+++ b/"><img src=x onerror=alert(1)>.ts',
  '@@ -0,0 +1 @@',
  '+ok'
].join('\n')

describe('unified diff rows (113.a.2.10 A4)', () => {
  it('WHEN a one-file diff is rendered THEN each row shows its old and new line numbers and its sign', () => {
    const container: HTMLElement = renderDiffFence({ body: APP_DIFF })

    const rows: HTMLTableRowElement[] = unifiedRowsOf({ section: sectionsOf({ container })[0] })
    expect(rows.map((row: HTMLTableRowElement): string[] => cellTextsOf({ row }))).toEqual([
      ['1', '1', '', 'const keep = 1'],
      ['2', '', '-', 'const value = 1'],
      ['', '2', '+', 'const value = 42'],
      ['3', '3', '', 'export {}']
    ])
  })

  it('WHEN a removed line is followed by an added line THEN the rows carry the removed and added classes', () => {
    const container: HTMLElement = renderDiffFence({ body: APP_DIFF })

    const section: HTMLElement = sectionsOf({ container })[0]
    expect(section.querySelectorAll('tbody.diff-rows--unified tr.diff-line--del')).toHaveLength(1)
    expect(section.querySelectorAll('tbody.diff-rows--unified tr.diff-line--add')).toHaveLength(1)
    expect(section.querySelectorAll('tbody.diff-rows--unified tr.diff-line--ctx')).toHaveLength(2)
  })

  it('WHEN a removed and an added line differ by words THEN only the changed words are marked on each side', () => {
    const container: HTMLElement = renderDiffFence({ body: APP_DIFF })

    const section: HTMLElement = sectionsOf({ container })[0]
    const [, removedRow, addedRow]: HTMLTableRowElement[] = unifiedRowsOf({ section })
    expect(removedRow.querySelector('.diff-word--del')?.textContent).toBe('1')
    expect(removedRow.querySelectorAll('.diff-word--del')).toHaveLength(1)
    expect(addedRow.querySelector('.diff-word--add')?.textContent).toBe('42')
    expect(addedRow.querySelectorAll('.diff-word--add')).toHaveLength(1)
    expect(removedRow.querySelector('.diff-code')?.textContent).toBe('const value = 1')
  })

  it('WHEN removed lines outnumber added lines THEN only the paired lines carry word marks', () => {
    const container: HTMLElement = renderDiffFence({
      body: ['@@ -1,2 +1 @@', '-const alpha = 1', '-const beta = 2', '+const alpha = 10'].join('\n')
    })

    const [alphaRow, betaRow]: HTMLTableRowElement[] = unifiedRowsOf({ section: sectionsOf({ container })[0] }).filter(
      (row: HTMLTableRowElement): boolean => row.classList.contains('diff-line--del')
    )
    expect(alphaRow.querySelector('.diff-word--del')?.textContent).toBe('1')
    expect(betaRow.querySelector('.diff-word--del')).toBeNull()
  })

  it('WHEN the file extension names a known language THEN the code cells carry syntax classes for that language', async () => {
    const container: HTMLElement = await renderColouredDiffFence({ body: APP_DIFF })

    const keepRow: HTMLTableRowElement = unifiedRowsOf({ section: sectionsOf({ container })[0] })[0]
    expect(keepRow.querySelector('.diff-code .hljs-keyword')?.textContent).toBe('const')
  })

  it('WHEN the path has no known extension and the fence names a language THEN the fence language is used', async () => {
    const body: string = [
      'diff --git a/script.zzz b/script.zzz',
      '--- a/script.zzz',
      '+++ b/script.zzz',
      '@@ -0,0 +1 @@',
      '+def run():'
    ].join('\n')

    const named: HTMLElement = await renderColouredDiffFence({ info: 'diff python', body })
    const plain: HTMLElement = await renderColouredDiffFence({ info: 'diff', body })

    expect(unifiedRowsOf({ section: sectionsOf({ container: named })[0] })[0].querySelector('.hljs-keyword')?.textContent).toBe('def')
    expect(unifiedRowsOf({ section: sectionsOf({ container: plain })[0] })[0].querySelector('.hljs-keyword')).toBeNull()
  })

  it('WHEN a snippet has no file header THEN its lines render as one unnamed section with line numbers from 1', () => {
    const container: HTMLElement = renderDiffFence({ body: '-old value\n+new value' })

    const sections: HTMLElement[] = sectionsOf({ container })
    expect(sections).toHaveLength(1)
    expect(sections[0].querySelector('.diff-file__path')?.textContent).toBe('Changes')
    expect(unifiedRowsOf({ section: sections[0] }).map((row: HTMLTableRowElement): string[] => cellTextsOf({ row }))).toEqual([
      ['1', '', '-', 'old value'],
      ['', '1', '+', 'new value']
    ])
  })

  it('WHEN a hunk has a no-newline marker THEN a full-width note row says so', () => {
    const container: HTMLElement = renderDiffFence({
      body: ['@@ -1 +1 @@', '-old', '\\ No newline at end of file', '+new'].join('\n')
    })

    const note: HTMLTableRowElement | null = sectionsOf({ container })[0].querySelector<HTMLTableRowElement>(
      'tbody.diff-rows--unified tr.diff-line--note'
    )
    expect(note?.textContent).toContain('No newline at end of file')
    expect(note?.cells).toHaveLength(1)
  })
})

describe('multi-file diffs (113.a.2.10 A5)', () => {
  it('WHEN a diff touches two files THEN each file has its own section with its own added and removed counts', () => {
    const container: HTMLElement = renderDiffFence({
      body: [
        'diff --git a/src/app.ts b/src/app.ts',
        '--- a/src/app.ts',
        '+++ b/src/app.ts',
        '@@ -1,3 +1,3 @@',
        ' const keep = 1',
        '-const value = 1',
        '+const value = 42',
        ' export {}',
        'diff --git a/src/b.ts b/src/b.ts',
        '--- a/src/b.ts',
        '+++ b/src/b.ts',
        '@@ -1 +1,3 @@',
        ' const base = 0',
        '+const extraOne = 1',
        '+const extraTwo = 2'
      ].join('\n')
    })

    const sections: HTMLElement[] = sectionsOf({ container })
    expect(sections).toHaveLength(2)
    expect(sections[0].querySelector('.diff-file__path')?.textContent).toBe('src/app.ts')
    expect(sections[0].querySelector('.diff-stat--add')?.textContent).toBe('+1')
    expect(sections[0].querySelector('.diff-stat--del')?.textContent).toBe('−1')
    expect(sections[1].querySelector('.diff-file__path')?.textContent).toBe('src/b.ts')
    expect(sections[1].querySelector('.diff-stat--add')?.textContent).toBe('+2')
    expect(sections[1].querySelector('.diff-stat--del')?.textContent).toBe('−0')
  })

  it('WHEN a file is deleted THEN its section is named by the removed path', () => {
    const container: HTMLElement = renderDiffFence({
      body: [
        'diff --git a/src/gone.ts b/src/gone.ts',
        'deleted file mode 100644',
        '--- a/src/gone.ts',
        '+++ /dev/null',
        '@@ -1,2 +0,0 @@',
        '-const gone = 1',
        '-export {}'
      ].join('\n')
    })

    const section: HTMLElement = sectionsOf({ container })[0]
    expect(section.querySelector('.diff-file__path')?.textContent).toBe('src/gone.ts')
    expect(section.querySelector('.diff-stat--del')?.textContent).toBe('−2')
  })
})

describe('Split and Unified layout (113.a.2.10 A6, 114 §4.4, 114.b.D)', () => {
  it('WHEN Split is pressed THEN the section switches layout, keeps the same rows and the segment shows Split pressed', () => {
    const container: HTMLElement = renderDiffFence({ body: APP_DIFF })
    const unifiedRows: string[][] = unifiedRowsOf({ section: sectionsOf({ container })[0] }).map((row) => cellTextsOf({ row }))
    expect(pressedLayoutsOf({ container })).toEqual({ unified: 'true', split: 'false' })

    switchDiffLayout({ button: layoutButtonOf({ container, layout: 'split' }) })

    const section: HTMLElement = sectionsOf({ container })[0]
    expect(section.getAttribute('data-layout')).toBe('split')
    expect(pressedLayoutsOf({ container })).toEqual({ unified: 'false', split: 'true' })
    expect(splitRowsOf({ section })).toHaveLength(unifiedRows.length - 1)
    switchDiffLayout({ button: layoutButtonOf({ container, layout: 'unified' }) })
  })

  it('WHEN Unified is pressed after Split THEN the section returns to the unified layout', () => {
    const container: HTMLElement = renderDiffFence({ body: APP_DIFF })

    switchDiffLayout({ button: layoutButtonOf({ container, layout: 'split' }) })
    switchDiffLayout({ button: layoutButtonOf({ container, layout: 'unified' }) })

    expect(sectionsOf({ container })[0].getAttribute('data-layout')).toBe('unified')
    expect(pressedLayoutsOf({ container })).toEqual({ unified: 'true', split: 'false' })
  })

  it('WHEN the split view is built THEN a removed line and its paired added line share one row', () => {
    const container: HTMLElement = renderDiffFence({ body: APP_DIFF })
    switchDiffLayout({ button: layoutButtonOf({ container, layout: 'split' }) })

    const rows: HTMLTableRowElement[] = splitRowsOf({ section: sectionsOf({ container })[0] })
    expect(rows).toHaveLength(3)
    expect(rows[1].querySelector('.diff-code--del')?.textContent).toBe('const value = 1')
    expect(rows[1].querySelector('.diff-code--add')?.textContent).toBe('const value = 42')
    switchDiffLayout({ button: layoutButtonOf({ container, layout: 'unified' }) })
  })

  it('WHEN a layout is shown THEN only that layout is in the DOM', () => {
    const container: HTMLElement = renderDiffFence({ body: APP_DIFF })
    expect(container.querySelector('tbody.diff-rows--split')).toBeNull()

    switchDiffLayout({ button: layoutButtonOf({ container, layout: 'split' }) })

    expect(container.querySelector('tbody.diff-rows--unified')).toBeNull()
    expect(container.querySelector('tbody.diff-rows--split')).not.toBeNull()
    switchDiffLayout({ button: layoutButtonOf({ container, layout: 'unified' }) })
  })

  it('WHEN one card switches layout THEN only that card is replaced and its neighbours keep their elements', () => {
    const container: HTMLElement = document.createElement('div')
    container.className = 'md-test-root'
    const otherDiff: string = APP_DIFF.replace(/app\.ts/g, 'neighbour.ts')
    container.innerHTML = renderMarkdown({ source: 'Before.\n\n```diff\n' + APP_DIFF + '\n```\n\nBetween.\n\n```diff\n' + otherDiff + '\n```\n' })
    const [firstCard, secondCard]: HTMLElement[] = Array.from(container.querySelectorAll<HTMLElement>('.codecard--diff'))
    const paragraphs: HTMLElement[] = Array.from(container.querySelectorAll<HTMLElement>('p'))

    switchDiffLayout({ button: layoutButtonOf({ container: firstCard, layout: 'split' }) })

    const cardsAfter: HTMLElement[] = Array.from(container.querySelectorAll<HTMLElement>('.codecard--diff'))
    expect(cardsAfter[0]).not.toBe(firstCard)
    expect(cardsAfter[0].querySelector('.diff-file')?.getAttribute('data-layout')).toBe('split')
    expect(cardsAfter[1]).toBe(secondCard)
    expect(cardsAfter[1].querySelector('.diff-file')?.getAttribute('data-layout')).toBe('unified')
    expect(Array.from(container.querySelectorAll<HTMLElement>('p'))).toEqual(paragraphs)
    switchDiffLayout({ button: layoutButtonOf({ container: cardsAfter[0], layout: 'unified' }) })
  })
})

describe('layout kept across re-renders (113.a.2.10 A6) and the live default (114.b.D)', () => {
  const OTHER_DIFF: string = APP_DIFF.replace(/app\.ts/g, 'other.ts')
  const SEEN_BEFORE_DIFF: string = APP_DIFF.replace(/app\.ts/g, 'seen.ts')
  const DRAWN_AFTER_DIFF: string = APP_DIFF.replace(/app\.ts/g, 'later.ts')

  it('WHEN a section was switched to split and the diff is rendered again THEN it shows split', () => {
    switchDiffLayout({ button: layoutButtonOf({ container: renderDiffFence({ body: APP_DIFF }), layout: 'split' }) })
    const rerendered: HTMLElement = renderDiffFence({ body: APP_DIFF })

    restoreDiffLayouts({ root: rerendered })

    expect(sectionsOf({ container: rerendered })[0].getAttribute('data-layout')).toBe('split')
    expect(pressedLayoutsOf({ container: rerendered })).toEqual({ unified: 'false', split: 'true' })
    switchDiffLayout({ button: layoutButtonOf({ container: rerendered, layout: 'unified' }) })
  })

  it('WHEN one diff is switched to split THEN a diff drawn before keeps unified and a diff first drawn after opens split', () => {
    renderDiffFence({ body: SEEN_BEFORE_DIFF })
    const switched: HTMLElement = renderDiffFence({ body: OTHER_DIFF })

    switchDiffLayout({ button: layoutButtonOf({ container: switched, layout: 'split' }) })
    const seenBefore: HTMLElement = renderDiffFence({ body: SEEN_BEFORE_DIFF })
    restoreDiffLayouts({ root: seenBefore })
    const drawnAfter: HTMLElement = renderDiffFence({ body: DRAWN_AFTER_DIFF })

    expect(sectionsOf({ container: seenBefore })[0].getAttribute('data-layout')).toBe('unified')
    expect(sectionsOf({ container: drawnAfter })[0].getAttribute('data-layout')).toBe('split')
    switchDiffLayout({ button: layoutButtonOf({ container: switched, layout: 'unified' }) })
  })

  it('WHEN a section was switched back to unified THEN restoring leaves a re-rendered diff unified', () => {
    const first: HTMLElement = renderDiffFence({ body: APP_DIFF })
    switchDiffLayout({ button: layoutButtonOf({ container: first, layout: 'split' }) })
    switchDiffLayout({ button: layoutButtonOf({ container: first, layout: 'unified' }) })
    const rerendered: HTMLElement = renderDiffFence({ body: APP_DIFF })

    restoreDiffLayouts({ root: rerendered })

    expect(sectionsOf({ container: rerendered })[0].getAttribute('data-layout')).toBe('unified')
  })

  it('WHEN only the second file of a diff was switched to split THEN restoring leaves the first file unified', () => {
    const twoFiles: string = APP_DIFF + '\n' + OTHER_DIFF
    const first: HTMLElement = renderDiffFence({ body: twoFiles })
    switchDiffLayout({ button: layoutButtonOf({ container: sectionsOf({ container: first })[1], layout: 'split' }) })
    const rerendered: HTMLElement = renderDiffFence({ body: twoFiles })

    restoreDiffLayouts({ root: rerendered })

    expect(sectionsOf({ container: rerendered }).map((section: HTMLElement): string | null => section.getAttribute('data-layout'))).toEqual([
      'unified',
      'split'
    ])
    switchDiffLayout({ button: layoutButtonOf({ container: sectionsOf({ container: rerendered })[1], layout: 'unified' }) })
  })
})

describe('copy of the raw diff (113.a.2.10 §4)', () => {
  it('WHEN a diff is rendered THEN the raw diff is not written into the HTML', () => {
    const container: HTMLElement = renderDiffFence({ body: APP_DIFF })

    expect(container.querySelector('[data-raw-diff]')).toBeNull()
    expect(container.querySelector('.codecard--diff')?.getAttribute('data-diff-key')).toMatch(/^[0-9a-f]{16}$/)
  })

  it('WHEN the card key matches no stored diff THEN no raw diff is returned', () => {
    const container: HTMLElement = renderDiffFence({ body: APP_DIFF })
    container.querySelector('.codecard--diff')?.setAttribute('data-diff-key', '0000000000000000')

    expect(rawDiffFor({ button: copyButtonOf({ container }) })).toBeNull()
  })

  it('WHEN a diff is rendered THEN its Copy button carries the raw diff text', () => {
    const container: HTMLElement = renderDiffFence({ body: APP_DIFF })

    expect(rawDiffFor({ button: copyButtonOf({ container }) })).toBe(APP_DIFF)
  })

  it('WHEN a diff touches one file THEN there is no top bar and the file header holds Copy (114.b.D)', () => {
    const container: HTMLElement = renderDiffFence({ body: APP_DIFF })

    expect(container.querySelector('.codecard--diff > .codecard__bar')).toBeNull()
    expect(copyButtonOf({ container }).closest('.diff-file__head')).not.toBeNull()
  })

  it('WHEN a diff touches two files THEN the top bar copies both and each file header copies only its file (114.b.D)', () => {
    const secondFile: string = APP_DIFF.replace(/app\.ts/g, 'second.ts')
    const container: HTMLElement = renderDiffFence({ body: APP_DIFF + '\n' + secondFile })
    const fileCopies: HTMLButtonElement[] = sectionsOf({ container }).map(
      (section: HTMLElement): HTMLButtonElement => section.querySelector<HTMLButtonElement>('.diff-file__head [data-action="copy-diff"]')!
    )

    expect(rawDiffFor({ button: container.querySelector<HTMLButtonElement>('.codecard__bar [data-action="copy-diff"]')! })).toBe(APP_DIFF + '\n' + secondFile)
    expect(rawDiffFor({ button: fileCopies[1] })).toBe(
      ['--- a/src/second.ts', '+++ b/src/second.ts', '@@ -1,3 +1,3 @@', ' const keep = 1', '-const value = 1', '+const value = 42', ' export {}'].join('\n')
    )
  })

  it('WHEN a diff has Windows line endings THEN the raw diff it copies has no carriage returns', () => {
    const container: HTMLElement = renderDiffFence({ body: APP_DIFF.replace(/\n/g, '\r\n') })

    expect(rawDiffFor({ button: copyButtonOf({ container }) })).toBe(APP_DIFF)
  })
})

describe('line numbers across hunks (113.a.2.10 A4)', () => {
  it('WHEN a file has two hunks THEN the second hunk numbers its lines from its own header', () => {
    const container: HTMLElement = renderDiffFence({
      body: [
        'diff --git a/src/a.py b/src/a.py',
        '--- a/src/a.py',
        '+++ b/src/a.py',
        '@@ -1,2 +1,2 @@',
        ' import os',
        '-x = 1',
        '+x = 2',
        '@@ -10,2 +10,3 @@',
        ' a',
        '+b',
        ' c'
      ].join('\n')
    })

    const rows: HTMLTableRowElement[] = unifiedRowsOf({ section: sectionsOf({ container })[0] })
    // The first hunk has three rows (context, removed, added); the second hunk's rows follow.
    expect(rows.slice(3).map((row: HTMLTableRowElement): string[] => cellTextsOf({ row }))).toEqual([
      ['10', '10', '', 'a'],
      ['', '11', '+', 'b'],
      ['11', '12', '', 'c']
    ])
  })
})

describe('escaped and attribute-free output (113.a.2.10 A9)', () => {
  it('WHEN a diff line holds raw HTML THEN the markup stays text and creates no element', () => {
    const container: HTMLElement = renderDiffFence({ body: HOSTILE_DIFF })

    expect(container.querySelector('img')).toBeNull()
    expect(container.querySelector('script')).toBeNull()
    const addRows: HTMLTableRowElement[] = unifiedRowsOf({ section: sectionsOf({ container })[0] })
    expect(addRows.map((row: HTMLTableRowElement): string => cellTextsOf({ row })[3])).toEqual([
      '<img src=x onerror=alert(1)>',
      '<script>alert(1)</script>'
    ])
  })

  it('WHEN a file path holds an HTML payload THEN the path is escaped text and creates no element', () => {
    const container: HTMLElement = renderDiffFence({ body: HOSTILE_PATH_DIFF })

    expect(container.querySelector('img')).toBeNull()
    expect(sectionsOf({ container })[0].querySelector('.diff-file__path')?.textContent).toBe(
      '"><img src=x onerror=alert(1)>.ts'
    )
  })

  it.each([
    ['an ordinary diff', APP_DIFF],
    ['a diff with markup in its lines', HOSTILE_DIFF],
    ['a diff with markup in its path', HOSTILE_PATH_DIFF]
  ])('WHEN %s is rendered THEN no element carries a style attribute or an event handler attribute', (_label: string, body: string) => {
    const container: HTMLElement = renderDiffFence({ body })

    const attributeNames: string[] = Array.from(container.querySelectorAll('*'), (element: Element): string[] =>
      Array.from(element.attributes, (attribute: Attr): string => attribute.name)
    ).flat()
    expect(attributeNames).not.toContain('style')
    expect(attributeNames.filter((name: string): boolean => name.startsWith('on'))).toEqual([])
  })
})

describe('truncation (113.a.2.10 §5)', () => {
  it('WHEN a diff has more than 5,000 lines THEN the first 5,000 lines are rendered and a Diff truncated row ends the section', () => {
    const lines: string[] = Array.from({ length: 5_001 }, (_: unknown, index: number): string => `+line ${index + 1}`)
    // The card alone, parsed once: the Markdown wrapper adds a second sanitising pass and parse of the same 5,000 rows
    // without changing what this test proves, and that doubled cost brushed the time limit on a loaded runner.
    const container: HTMLElement = document.createElement('div')
    container.innerHTML = renderCodeDiff({ source: lines.join('\n') + '\n', defaultLanguage: null, highlighter: markdownCodeHighlighter })

    const section: HTMLElement = sectionsOf({ container })[0]
    expect(section.querySelectorAll('tbody.diff-rows--unified tr.diff-line--add')).toHaveLength(5_000)
    expect(section.querySelector('tbody.diff-rows--unified tr.diff-line--truncated')?.textContent).toContain(
      'Diff truncated: showing the first 5000 of 5001 lines.'
    )
  }, 15_000)

  it('WHEN a diff is larger than 1 MiB THEN rendering stops at 1 MiB and the raw copy holds only the shown text', () => {
    const longLines: string[] = Array.from({ length: 40 }, (): string => '+' + 'x'.repeat(40_000))

    const container: HTMLElement = renderDiffFence({ body: longLines.join('\n') })

    const section: HTMLElement = sectionsOf({ container })[0]
    const shownRows: number = section.querySelectorAll('tbody.diff-rows--unified tr.diff-line--add').length
    expect(shownRows).toBeGreaterThan(0)
    expect(shownRows).toBeLessThan(40)
    expect(section.querySelector('tbody.diff-rows--unified tr.diff-line--truncated')?.textContent).toContain('Diff truncated')
    expect(rawDiffFor({ button: copyButtonOf({ container }) })?.length).toBeLessThanOrEqual(1_048_576)
  })
})

describe('diff card views (114 §4.4)', () => {
  it('WHEN a fence names a binary change and a pure rename THEN each file is one note row (114.b.D)', () => {
    const container: HTMLElement = renderDiffFence({
      body: [
        'diff --git a/logo.png b/logo.png',
        'Binary files a/logo.png and b/logo.png differ',
        'diff --git a/old.ts b/new.ts',
        'similarity index 100%',
        'rename from old.ts',
        'rename to new.ts'
      ].join('\n')
    })

    expect(sectionsOf({ container }).map((section: HTMLElement): string => section.querySelector('tbody')?.textContent ?? '')).toEqual([
      'Binary file changed',
      'Renamed old.ts → new.ts'
    ])
  })

  it('WHEN the only change of a fence file is its line endings THEN a Line endings changed row comes first and its rows stay (114.b.D)', () => {
    const container: HTMLElement = renderDiffFence({ body: ['--- a/crlf.txt', '+++ b/crlf.txt', '@@ -1 +1 @@', '-same\r', '+same'].join('\n') })

    const section: HTMLElement = sectionsOf({ container })[0]
    expect(section.querySelector('tr.diff-line--note')?.textContent).toBe('Line endings changed')
    expect(unifiedRowsOf({ section }).map((row) => cellTextsOf({ row }).at(-1))).toEqual(['Line endings changed', 'same', 'same'])
  })

  it('WHEN a fence file has a real change THEN it has no line endings note', () => {
    expect(renderDiffFence({ body: APP_DIFF.replace(/app\.ts/g, 'real.ts') }).querySelector('tr.diff-line--note')).toBeNull()
  })

  it('WHEN a diff touches three files THEN a file list with each path and its counts comes first', () => {
    const body: string = ['a', 'b', 'c'].map((name: string): string => APP_DIFF.replace(/app\.ts/g, `${name}.ts`)).join('\n')

    const container: HTMLElement = renderDiffFence({ body })

    const items: string[] = Array.from(container.querySelectorAll('ul.diff-filelist li'), (item: Element): string => item.textContent ?? '')
    expect(items).toEqual(['src/a.ts+1−1', 'src/b.ts+1−1', 'src/c.ts+1−1'])
  })

  it('WHEN a diff touches two files THEN there is no file list', () => {
    const container: HTMLElement = renderDiffFence({ body: APP_DIFF + '\n' + APP_DIFF.replace(/app\.ts/g, 'two.ts') })

    expect(container.querySelector('ul.diff-filelist')).toBeNull()
  })

  it('WHEN a file is collapsed THEN its rows leave the DOM and come back when it is opened again', () => {
    const body: string = APP_DIFF.replace(/app\.ts/g, 'collapse.ts')
    const container: HTMLElement = renderDiffFence({ body })
    const toggleFile = (): void =>
      withCards({ root: container, step: (cards) => cards.toggleFile({ button: container.querySelector<HTMLElement>('[data-action="toggle-file"]')! }) })

    toggleFile()

    expect(sectionsOf({ container })[0].getAttribute('data-collapsed')).toBe('on')
    expect(container.querySelector('tbody')).toBeNull()
    toggleFile()
    expect(unifiedRowsOf({ section: sectionsOf({ container })[0] })).toHaveLength(4)
  })

  it('WHEN a folded run of unchanged lines is expanded THEN its lines appear in place with both numbers', () => {
    const oldText: string = Array.from({ length: 20 }, (_: unknown, index: number): string => `line ${index + 1}`).join('\n') + '\n'
    const newText: string = oldText.replace('line 18\n', 'line eighteen\n')
    const container: HTMLElement = document.createElement('div')
    const documents: DiffDocumentRegistry = new DiffDocumentRegistry()
    const viewStates: DiffViewStateStore = new DiffViewStateStore({ storage: null })
    container.innerHTML = renderDiffCardHtml({
      input: 'texts',
      buildDocument: () => diffFromTexts({ path: 'notes.txt', oldText, newText }),
      highlighter: markdownCodeHighlighter,
      documents,
      viewStates
    })
    const cards: DiffCardController = new DiffCardController({ root: container, highlighter: markdownCodeHighlighter, documents, viewStates })
    const foldButton: HTMLElement = container.querySelector<HTMLElement>('[data-action="expand-region"]')!
    expect(foldButton.textContent).toBe('⋯ Expand 14 unchanged lines')

    cards.toggleRegion({ button: foldButton })
    cards.dispose()

    const rows: string[][] = unifiedRowsOf({ section: sectionsOf({ container })[0] }).map((row) => cellTextsOf({ row }))
    expect(rows.slice(0, 2)).toEqual([
      ['1', '1', '', 'line 1'],
      ['2', '2', '', 'line 2']
    ])
    expect(rows).toHaveLength(21)
    expect(container.querySelector('[data-action="expand-region"]')).toBeNull()
  })

  it('WHEN a 4,800-line diff is rendered THEN its HTML is at most 1.3 MB and a rebuild of it is a cache lookup', async () => {
    const body: string = [
      '--- a/src/big.ts',
      '+++ b/src/big.ts',
      '@@ -1,3600 +1,3600 @@',
      ...Array.from({ length: 1_200 }, (_: unknown, index: number): string[] => [
        ` const keep${index} = ${index}`,
        `-const value${index} = ${index}`,
        `+const value${index} = ${index + 1}`,
        ` export { value${index} }`
      ]).flat()
    ].join('\n')
    const documents: DiffDocumentRegistry = new DiffDocumentRegistry()
    const viewStates: DiffViewStateStore = new DiffViewStateStore({ storage: null })
    let documentBuilds: number = 0
    const renderCard = (): string =>
      renderDiffCardHtml({
        input: 'large-diff',
        buildDocument: () => {
          documentBuilds += 1
          return diffFromUnified({ source: body + '\n', defaultLanguageName: null })
        },
        highlighter: markdownCodeHighlighter,
        documents,
        viewStates
      })
    renderCard()
    await markdownCodeHighlighter.settled()
    const colouredHtml: string = renderCard()
    const coloured: HTMLElement = document.createElement('div')
    coloured.innerHTML = colouredHtml
    const tokenizeCallsBeforeRebuild: number = markdownCodeHighlighter.stats().tokenizeCalls

    const rebuilt: string = renderCard()

    expect(coloured.querySelectorAll('tr.diff-line:not(.diff-line--hunk)')).toHaveLength(4_800)
    expect(coloured.querySelector('.codecard--diff')?.hasAttribute('data-highlight')).toBe(false)
    expect(new TextEncoder().encode(colouredHtml).length).toBeLessThanOrEqual(1_300_000)
    // A rebuild is a cache lookup, proved by what it does rather than by a wall clock that a loaded runner stretches:
    // the document is never parsed again and no source is tokenised again.
    expect(documentBuilds).toBe(1)
    expect(markdownCodeHighlighter.stats().tokenizeCalls).toBe(tokenizeCallsBeforeRebuild)
    expect(rebuilt).toBe(colouredHtml)
  }, 20_000)
})

describe('editor buttons on diff file headers (114.a.6)', () => {
  function renderToolCard({ input, document: buildDocument, worktreePath }: {
    readonly input: string
    readonly document: () => ReturnType<typeof diffFromTexts>
    readonly worktreePath: string | null
  }): { readonly container: HTMLElement; readonly documents: DiffDocumentRegistry; readonly viewStates: DiffViewStateStore } {
    const container: HTMLElement = document.createElement('div')
    const documents: DiffDocumentRegistry = new DiffDocumentRegistry()
    const viewStates: DiffViewStateStore = new DiffViewStateStore({ storage: null })
    container.innerHTML = renderDiffCardHtml({ input, buildDocument, highlighter: markdownCodeHighlighter, documents, viewStates, worktreePath })
    return { container, documents, viewStates }
  }

  function editorButtonsOf({ container }: { readonly container: HTMLElement }): Record<string, string>[] {
    return [...container.querySelectorAll<HTMLElement>('.diff-file__head [data-action="open-in-editor"]')].map((button: HTMLElement) => ({
      label: button.textContent ?? '',
      path: button.dataset.path ?? '',
      mode: button.dataset.mode ?? '',
      line: button.dataset.line ?? 'none'
    }))
  }

  it('offers Open file and Open diff in editor for a file inside the worktree, with no line and no inline handler', () => {
    const { container } = renderToolCard({
      input: 'inside',
      document: () => diffFromTexts({ path: '/work/slo/src/a.ts', oldText: 'a\n', newText: 'b\n' }),
      worktreePath: '/work/slo'
    })

    expect(editorButtonsOf({ container })).toEqual([
      { label: 'Open file', path: '/work/slo/src/a.ts', mode: 'file', line: 'none' },
      { label: 'Open diff in editor', path: '/work/slo/src/a.ts', mode: 'diff', line: 'none' }
    ])
    expect(container.innerHTML).not.toMatch(/\son\w+=/)
  })

  it('offers nothing for a path outside the worktree, or without a viewed session', () => {
    const outside = renderToolCard({ input: 'outside', document: () => diffFromTexts({ path: '/etc/a.ts', oldText: 'a\n', newText: 'b\n' }), worktreePath: '/work/slo' })
    const noSession = renderToolCard({ input: 'none', document: () => diffFromTexts({ path: 'src/a.ts', oldText: 'a\n', newText: 'b\n' }), worktreePath: null })

    expect(editorButtonsOf(outside)).toEqual([])
    expect(editorButtonsOf(noSession)).toEqual([])
  })

  it('offers only the diff for a file the change deleted', () => {
    const container: HTMLElement = renderDiffFence({
      body: ['--- a/src/gone.ts', '+++ /dev/null', '@@ -1 +0,0 @@', '-a'].join('\n'),
      worktreePath: '/work/slo'
    })

    expect(editorButtonsOf({ container }).map((button) => button.mode)).toEqual(['diff'])
  })

  it('keeps the buttons when the card is redrawn for a layout switch', () => {
    const { container, documents, viewStates } = renderToolCard({
      input: 'redrawn',
      document: () => diffFromTexts({ path: 'src/a.ts', oldText: 'a\n', newText: 'b\n' }),
      worktreePath: '/work/slo'
    })
    const cards: DiffCardController = new DiffCardController({
      root: container,
      highlighter: markdownCodeHighlighter,
      documents,
      viewStates,
      worktreePathOf: (): string => '/work/slo'
    })

    cards.switchLayout({ button: layoutButtonOf({ container, layout: 'split' }) })
    cards.dispose()

    expect(editorButtonsOf({ container }).map((button) => button.mode)).toEqual(['file', 'diff'])
  })
})
