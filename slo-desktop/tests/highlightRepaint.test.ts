// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'
import { parseFenceInfo } from '../src/renderer/src/markdown/fenceInfo'
import { createCodeHighlighter } from '../src/renderer/src/markdown/highlighter/codeHighlighter'
import { createHighlightJsEngine } from '../src/renderer/src/markdown/highlighter/highlightJsAdapter'
import { HighlightRepaint } from '../src/renderer/src/markdown/highlighter/highlightRepaint'
import type { CodeHighlighter } from '../src/renderer/src/markdown/highlighter/types'
import { renderCodeSnippetHtml } from '../src/renderer/src/markdown/snippet/renderCodeSnippetHtml'

/** 114 §2.4 rule 2: a filled key repaints only its own cards. */

function freshHighlighter(): CodeHighlighter {
  return createCodeHighlighter({ engine: createHighlightJsEngine() })
}

function cardHtml({ code, info, highlighter }: { readonly code: string; readonly info: string; readonly highlighter: CodeHighlighter }): string {
  return renderCodeSnippetHtml({ code, fenceInfo: parseFenceInfo({ text: info }), isClosed: true, highlighter })
}

function repaintFor({ highlighter, root }: { readonly highlighter: CodeHighlighter; readonly root: HTMLElement }): HighlightRepaint {
  return new HighlightRepaint({
    highlighter,
    root,
    renderSnippetCard: ({ code, info }: { readonly code: string; readonly info: string }): string => cardHtml({ code, info, highlighter })
  })
}

function cardsOf({ root }: { readonly root: HTMLElement }): HTMLElement[] {
  return [...root.querySelectorAll<HTMLElement>('.codecard--snippet')]
}

describe('HighlightRepaint (114 §2.4)', () => {
  it('swaps only the cards of the filled key and leaves unrelated cards untouched', async () => {
    const highlighter: CodeHighlighter = freshHighlighter()
    const otherHighlighter: CodeHighlighter = freshHighlighter()
    const root: HTMLDivElement = document.createElement('div')
    root.innerHTML =
      cardHtml({ code: 'let a = 1', info: 'ts', highlighter }) + cardHtml({ code: 'let b = 2', info: 'ts', highlighter: otherHighlighter })
    const [, unrelatedBefore] = cardsOf({ root })
    repaintFor({ highlighter, root })

    await highlighter.highlight({ code: 'let a = 1', languageName: 'ts' })

    const [matched, unrelated] = cardsOf({ root })
    expect(matched.hasAttribute('data-highlight')).toBe(false)
    expect(matched.querySelector('.hljs-keyword')?.textContent).toBe('let')
    expect(unrelated).toBe(unrelatedBefore)
    expect(unrelated.getAttribute('data-highlight')).toBe('pending')
  })

  it('keeps the toggles a card had when it is swapped', async () => {
    const highlighter: CodeHighlighter = freshHighlighter()
    const root: HTMLDivElement = document.createElement('div')
    root.innerHTML = cardHtml({ code: 'let a = 1', info: 'ts', highlighter })
    cardsOf({ root })[0].setAttribute('data-wrap', 'on')
    cardsOf({ root })[0].setAttribute('data-line-numbers', 'on')
    repaintFor({ highlighter, root })

    await highlighter.highlight({ code: 'let a = 1', languageName: 'ts' })

    expect(cardsOf({ root })[0].getAttribute('data-wrap')).toBe('on')
    expect(cardsOf({ root })[0].getAttribute('data-line-numbers')).toBe('on')
    expect(cardsOf({ root })[0].querySelector('[data-action="toggle-wrap"]')?.getAttribute('aria-pressed')).toBe('true')
    expect(cardsOf({ root })[0].querySelector('[data-action="toggle-lines"]')?.getAttribute('aria-pressed')).toBe('true')
  })

  it('colours a pending card rebuilt from stale HTML when its colours are already cached', async () => {
    const highlighter: CodeHighlighter = freshHighlighter()
    const root: HTMLDivElement = document.createElement('div')
    const staleHtml: string = cardHtml({ code: 'let a = 1', info: 'ts', highlighter })
    const repaint: HighlightRepaint = repaintFor({ highlighter, root })
    await highlighter.highlight({ code: 'let a = 1', languageName: 'ts' })
    root.innerHTML = staleHtml

    repaint.repaintReadyCards()

    expect(cardsOf({ root })[0].querySelector('.hljs-keyword')?.textContent).toBe('let')
  })

  it('queues a highlight for a pending card whose colours are not cached, then swaps it', async () => {
    const highlighter: CodeHighlighter = freshHighlighter()
    const root: HTMLDivElement = document.createElement('div')
    root.innerHTML = cardHtml({ code: 'let a = 1', info: 'ts', highlighter })
    const repaint: HighlightRepaint = repaintFor({ highlighter, root })

    repaint.repaintReadyCards()
    await highlighter.settled()

    expect(cardsOf({ root })[0].querySelector('.hljs-keyword')?.textContent).toBe('let')
  })
})
