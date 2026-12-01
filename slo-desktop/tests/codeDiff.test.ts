// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'
import { rawDiffFor, restoreDiffLayouts, toggleDiffLayout } from '../src/renderer/src/markdown/codeDiff'
import { renderMarkdown } from '../src/renderer/src/markdown/renderMarkdown'

/**
 * Renders a diff body as one fenced block through renderMarkdown, so the assertions read the
 * DOMPurify-sanitized DOM an answer produces (113.a.2.10 §4, §5).
 */
function renderDiffFence({ info = 'diff', body }: { readonly info?: string; readonly body: string }): HTMLElement {
  const container: HTMLDivElement = document.createElement('div')
  container.innerHTML = renderMarkdown({ source: '```' + info + '\n' + body + '\n```\n' })
  return container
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

  it('WHEN the file extension names a known language THEN the code cells carry syntax classes for that language', () => {
    const container: HTMLElement = renderDiffFence({ body: APP_DIFF })

    const keepRow: HTMLTableRowElement = unifiedRowsOf({ section: sectionsOf({ container })[0] })[0]
    expect(keepRow.querySelector('.diff-code .hljs-keyword')?.textContent).toBe('const')
  })

  it('WHEN the path has no known extension and the fence names a language THEN the fence language is used', () => {
    const body: string = [
      'diff --git a/script.zzz b/script.zzz',
      '--- a/script.zzz',
      '+++ b/script.zzz',
      '@@ -0,0 +1 @@',
      '+def run():'
    ].join('\n')

    const named: HTMLElement = renderDiffFence({ info: 'diff python', body })
    const plain: HTMLElement = renderDiffFence({ info: 'diff', body })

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

describe('Split and Unified layout (113.a.2.10 A6)', () => {
  it('WHEN the Split button is pressed THEN the section switches layout and keeps the same rows', () => {
    const container: HTMLElement = renderDiffFence({ body: APP_DIFF })
    const section: HTMLElement = sectionsOf({ container })[0]
    const unifiedBody: Element | null = section.querySelector('tbody.diff-rows--unified')
    const toggle: HTMLButtonElement = section.querySelector<HTMLButtonElement>('button[data-action="diff-layout"]')!
    expect(toggle.getAttribute('aria-pressed')).toBe('false')

    toggleDiffLayout({ button: toggle })

    expect(section.getAttribute('data-layout')).toBe('split')
    expect(toggle.textContent).toBe('Unified')
    expect(toggle.getAttribute('aria-pressed')).toBe('true')
    expect(section.querySelector('tbody.diff-rows--unified')).toBe(unifiedBody)
  })

  it('WHEN the Unified button is pressed again THEN the section returns to the unified layout', () => {
    const container: HTMLElement = renderDiffFence({ body: APP_DIFF })
    const section: HTMLElement = sectionsOf({ container })[0]
    const toggle: HTMLButtonElement = section.querySelector<HTMLButtonElement>('button[data-action="diff-layout"]')!

    toggleDiffLayout({ button: toggle })
    toggleDiffLayout({ button: toggle })

    expect(section.getAttribute('data-layout')).toBe('unified')
    expect(toggle.textContent).toBe('Split')
    expect(toggle.getAttribute('aria-pressed')).toBe('false')
  })

  it('WHEN the split view is built THEN a removed line and its paired added line share one row', () => {
    const container: HTMLElement = renderDiffFence({ body: APP_DIFF })

    const rows: HTMLTableRowElement[] = splitRowsOf({ section: sectionsOf({ container })[0] })
    expect(rows).toHaveLength(3)
    expect(rows[1].querySelector('.diff-code--del')?.textContent).toBe('const value = 1')
    expect(rows[1].querySelector('.diff-code--add')?.textContent).toBe('const value = 42')
  })
})

describe('layout kept across re-renders (113.a.2.10 A6)', () => {
  const OTHER_DIFF: string = APP_DIFF.replace(/app\.ts/g, 'other.ts')

  function toggleOf({ container }: { readonly container: HTMLElement }): HTMLButtonElement {
    return container.querySelector<HTMLButtonElement>('button[data-action="diff-layout"]')!
  }

  it('WHEN a section was switched to split and the diff is rendered again THEN restoring shows it split', () => {
    toggleDiffLayout({ button: toggleOf({ container: renderDiffFence({ body: APP_DIFF }) }) })
    const rerendered: HTMLElement = renderDiffFence({ body: APP_DIFF })
    const otherDiff: HTMLElement = renderDiffFence({ body: OTHER_DIFF })

    restoreDiffLayouts({ root: rerendered })
    restoreDiffLayouts({ root: otherDiff })

    expect(sectionsOf({ container: rerendered })[0].getAttribute('data-layout')).toBe('split')
    expect(toggleOf({ container: rerendered }).textContent).toBe('Unified')
    expect(toggleOf({ container: rerendered }).getAttribute('aria-pressed')).toBe('true')
    expect(sectionsOf({ container: otherDiff })[0].getAttribute('data-layout')).toBe('unified')
    toggleDiffLayout({ button: toggleOf({ container: rerendered }) })
  })

  it('WHEN a section was switched back to unified THEN restoring leaves a re-rendered diff unified', () => {
    const first: HTMLElement = renderDiffFence({ body: APP_DIFF })
    toggleDiffLayout({ button: toggleOf({ container: first }) })
    toggleDiffLayout({ button: toggleOf({ container: first }) })
    const rerendered: HTMLElement = renderDiffFence({ body: APP_DIFF })

    restoreDiffLayouts({ root: rerendered })

    expect(sectionsOf({ container: rerendered })[0].getAttribute('data-layout')).toBe('unified')
  })

  it('WHEN only the second file of a diff was switched to split THEN restoring leaves the first file unified', () => {
    const twoFiles: string = APP_DIFF + '\n' + OTHER_DIFF
    const first: HTMLElement = renderDiffFence({ body: twoFiles })
    const secondToggle: HTMLButtonElement = sectionsOf({ container: first })[1].querySelector<HTMLButtonElement>('button[data-action="diff-layout"]')!
    toggleDiffLayout({ button: secondToggle })
    const rerendered: HTMLElement = renderDiffFence({ body: twoFiles })

    restoreDiffLayouts({ root: rerendered })

    expect(sectionsOf({ container: rerendered }).map((section: HTMLElement): string | null => section.getAttribute('data-layout'))).toEqual([
      'unified',
      'split'
    ])
    toggleDiffLayout({ button: secondToggle })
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

    const container: HTMLElement = renderDiffFence({ body: lines.join('\n') })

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
