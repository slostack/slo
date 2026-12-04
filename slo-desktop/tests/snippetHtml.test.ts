// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest'
import { parseFenceInfo } from '../src/renderer/src/markdown/fenceInfo'
import { createCodeHighlighter } from '../src/renderer/src/markdown/highlighter/codeHighlighter'
import { createHighlightJsEngine } from '../src/renderer/src/markdown/highlighter/highlightJsAdapter'
import type { CodeHighlighter } from '../src/renderer/src/markdown/highlighter/types'
import { renderCodeSnippetHtml } from '../src/renderer/src/markdown/snippet/renderCodeSnippetHtml'
import { SnippetViewStateStore } from '../src/renderer/src/markdown/snippet/snippetViewState'

/** 114 §3.4: the card HTML. Uses the real highlight.js engine. */

function freshHighlighter(): CodeHighlighter {
  return createCodeHighlighter({ engine: createHighlightJsEngine() })
}

interface RenderCardOptions {
  readonly code: string
  readonly info?: string
  readonly isClosed?: boolean
  readonly highlighter?: CodeHighlighter
}

function renderCard({ code, info = 'ts', isClosed = true, highlighter = freshHighlighter() }: RenderCardOptions): HTMLElement {
  const container: HTMLDivElement = document.createElement('div')
  container.innerHTML = renderCodeSnippetHtml({ code, fenceInfo: parseFenceInfo({ text: info }), isClosed, highlighter })
  return container.firstElementChild as HTMLElement
}

async function colouredCard({ code, info = 'ts' }: { readonly code: string; readonly info?: string }): Promise<HTMLElement> {
  const highlighter: CodeHighlighter = freshHighlighter()
  await highlighter.highlight({ code, languageName: parseFenceInfo({ text: info }).languageName })
  return renderCard({ code, info, highlighter })
}

function numberedLines({ count }: { readonly count: number }): string {
  return Array.from({ length: count }, (_unused: unknown, index: number): string => `let v${index} = ${index}`).join('\n')
}

describe('renderCodeSnippetHtml (114 §3.4)', () => {
  it('writes no style attribute anywhere when the card is coloured', async () => {
    const html: string = (await colouredCard({ code: 'export const a = "x" // c\n' })).outerHTML

    expect(html).not.toContain('style=')
    expect(html).toContain('hljs-keyword')
  })

  it('escapes HTML in the code when the code holds a script element', () => {
    const card: HTMLElement = renderCard({ code: '<script>alert(1)</script>', info: 'html' })

    expect(card.querySelector('script')).toBeNull()
    expect(card.querySelector('code')?.textContent).toBe('<script>alert(1)</script>')
  })

  it('numbers lines from the fence start line', () => {
    const card: HTMLElement = renderCard({ code: 'a\nb\nc\nd', info: 'ts src/a.ts:40' })

    expect([...card.querySelectorAll('.code-line')].map((line: Element): string | null => line.getAttribute('data-n'))).toEqual(['40', '41', '42', '43'])
    expect(card.getAttribute('data-file-path')).toBe('src/a.ts')
    expect(card.querySelector('.codecard__file')?.textContent).toBe('src/a.ts')
  })

  it('marks the highlighted ranges, counted within the snippet', () => {
    const card: HTMLElement = renderCard({ code: 'a\nb\nc\nd\ne', info: 'ts src/a.ts:40 {2-3,5}' })

    const marked: string[] = [...card.querySelectorAll('.code-line--hl')].map((line: Element): string => line.getAttribute('data-n') ?? '')
    expect(marked).toEqual(['41', '42', '44'])
  })

  it('turns line numbers off for three lines and on for four', () => {
    expect(renderCard({ code: 'a\nb\nc' }).getAttribute('data-line-numbers')).toBe('off')
    expect(renderCard({ code: 'a\nb\nc\nd' }).getAttribute('data-line-numbers')).toBe('on')
  })

  it('marks Lines pressed and Wrap not pressed on a four-line card, and a toggle flips the pressed state (114.b.D)', () => {
    const card: HTMLElement = renderCard({ code: 'a\nb\nc\nd' })
    const pressedOf = (action: string): string | null => card.querySelector(`[data-action="${action}"]`)?.getAttribute('aria-pressed') ?? null
    expect([pressedOf('toggle-lines'), pressedOf('toggle-wrap')]).toEqual(['true', 'false'])

    new SnippetViewStateStore().toggle({ card, toggle: 'wrap' })
    new SnippetViewStateStore().toggle({ card, toggle: 'lines' })

    expect([pressedOf('toggle-lines'), pressedOf('toggle-wrap')]).toEqual(['false', 'true'])
  })

  it('folds a 31-line snippet and names the line count on the button, but not a 30-line one', () => {
    const folded: HTMLElement = renderCard({ code: numberedLines({ count: 31 }) })
    const unfolded: HTMLElement = renderCard({ code: numberedLines({ count: 30 }) })

    expect(folded.getAttribute('data-collapsed')).toBe('on')
    expect(folded.querySelector('button[data-action="expand-snippet"]')?.textContent).toBe('Show all 31 lines')
    expect(unfolded.hasAttribute('data-collapsed')).toBe(false)
    expect(unfolded.querySelector('button[data-action="expand-snippet"]')).toBeNull()
  })

  it('renders an open fence as plain code with no header, key or highlight call', () => {
    const highlighter: CodeHighlighter = freshHighlighter()
    const highlight = vi.spyOn(highlighter, 'highlight')

    const card: HTMLElement = renderCard({ code: 'const a = 1\n', isClosed: false, highlighter })

    expect(card.querySelector('figcaption')).toBeNull()
    expect(card.hasAttribute('data-snippet-key')).toBe(false)
    expect(card.querySelector('code')?.textContent).toBe('const a = 1\n')
    expect(highlight).not.toHaveBeenCalled()
  })

  it('keeps a right-to-left override and a zero-width space as written', async () => {
    const code: string = 'const a = "‮abc​"'

    expect((await colouredCard({ code })).querySelector('code')?.textContent).toBe(code)
  })

  it('keeps tabs as written', async () => {
    const code: string = 'if (a) {\n\treturn 1\n}'

    expect((await colouredCard({ code })).querySelector('code')?.textContent).toBe(code)
  })

  it('shows the grammar note when the grammar could not load', async () => {
    vi.spyOn(console, 'warn').mockImplementation((): void => undefined)
    const highlighter: CodeHighlighter = createCodeHighlighter({
      engine: createHighlightJsEngine({ lazyLoaders: { dockerfile: () => Promise.reject(new Error('chunk missing')) } })
    })
    await highlighter.highlight({ code: 'FROM a', languageName: 'dockerfile' })

    const card: HTMLElement = renderCard({ code: 'FROM a', info: 'dockerfile', highlighter })

    expect(card.querySelector('.codecard__note')?.textContent).toBe('Could not load the dockerfile grammar; showing plain text.')
  })

  it('shows the limit note when only the first lines are coloured', async () => {
    const highlighter: CodeHighlighter = createCodeHighlighter({ engine: createHighlightJsEngine(), limits: { maxLines: 2, maxBytes: 1_000 } })
    const code: string = 'let a = 1\nlet b = 2\nlet c = 3'
    await highlighter.highlight({ code, languageName: 'ts' })

    const card: HTMLElement = renderCard({ code, highlighter })

    expect(card.querySelector('.codecard__note')?.textContent).toBe('Highlighting stops after 2,000 lines.')
    expect(card.querySelector('code')?.textContent).toBe(code)
  })

  it('marks a closed card pending until its colours are cached', async () => {
    const highlighter: CodeHighlighter = freshHighlighter()

    expect(renderCard({ code: 'let a = 1', highlighter }).getAttribute('data-highlight')).toBe('pending')
    await highlighter.highlight({ code: 'let a = 1', languageName: 'ts' })
    expect(renderCard({ code: 'let a = 1', highlighter }).hasAttribute('data-highlight')).toBe(false)
  })

  it('keeps each line break inside its line so a folded card adds no blank rows and the text equals the source', async () => {
    const code: string = numberedLines({ count: 35 }) + '\n'

    const card: HTMLElement = await colouredCard({ code })

    const lines: Element[] = [...card.querySelectorAll('.code-line')]
    expect(lines).toHaveLength(35)
    expect(lines.every((line: Element): boolean => line.textContent?.endsWith('\n') ?? false)).toBe(true)
    expect([...(card.querySelector('code')?.childNodes ?? [])].every((node: ChildNode): boolean => node.nodeType === Node.ELEMENT_NODE)).toBe(true)
    expect(card.querySelector('code')?.textContent).toBe(code)
  })
})

describe('Open in editor on a snippet (114.a.6)', () => {
  function renderIn({ info, worktreePath }: { readonly info: string; readonly worktreePath: string | null }): HTMLElement {
    const container: HTMLDivElement = document.createElement('div')
    container.innerHTML = renderCodeSnippetHtml({ code: 'a\n', fenceInfo: parseFenceInfo({ text: info }), isClosed: true, highlighter: freshHighlighter(), worktreePath })
    return container.firstElementChild as HTMLElement
  }

  it('offers Open in editor at the fence start line for a file inside the worktree', () => {
    const button: HTMLElement | null = renderIn({ info: 'ts src/a.ts:40', worktreePath: '/work/slo' }).querySelector('[data-action="open-in-editor"]')

    expect(button?.dataset).toMatchObject({ path: 'src/a.ts', line: '40', mode: 'file' })
    expect(button?.textContent).toBe('Open in editor ↗')
    expect(button?.getAttributeNames().filter((name: string) => name.startsWith('on'))).toEqual([])
  })

  it('shows no button for a path outside the worktree, a card without a file name, or no viewed session', () => {
    expect(renderIn({ info: 'ts /etc/hosts.ts', worktreePath: '/work/slo' }).querySelector('[data-action="open-in-editor"]')).toBeNull()
    expect(renderIn({ info: 'ts ../x.ts', worktreePath: '/work/slo' }).querySelector('[data-action="open-in-editor"]')).toBeNull()
    expect(renderIn({ info: 'ts', worktreePath: '/work/slo' }).querySelector('[data-action="open-in-editor"]')).toBeNull()
    expect(renderIn({ info: 'ts src/a.ts', worktreePath: null }).querySelector('[data-action="open-in-editor"]')).toBeNull()
  })
})
