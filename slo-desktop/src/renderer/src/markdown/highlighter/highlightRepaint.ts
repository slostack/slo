import { parseFenceInfo } from '../fenceInfo'
import type { CodeHighlighter, HighlightOutcome } from './types'

/**
 * Puts colours into cards drawn before they were ready (114 §2.4 rule 2). A card rendered on a cache miss is
 * plain and marked `data-highlight="pending"`; when its key fills, only the cards with that key are replaced by
 * a freshly built card. The chat column is rebuilt from cached HTML that may still hold plain cards, so after
 * each rebuild `repaintReadyCards` swaps those whose colours are ready and queues the rest.
 *
 * A card is rebuilt from its own DOM: the code's `textContent` is the source (see renderCodeSnippetHtml) and
 * `data-fence-info` is the info string. The new card keeps the old card's toggles.
 */

export interface HighlightRepaintOptions {
  readonly highlighter: CodeHighlighter
  /** The element whose snippet cards this repaint owns, such as the chat column. */
  readonly root: ParentNode
  /** Builds sanitized, closed card HTML for one snippet. */
  readonly renderSnippetCard: (input: { readonly code: string; readonly info: string }) => string
  /** Runs a change made between renders, so the owner can keep its scroll position. Defaults to running it. */
  readonly applyLateChange?: (change: () => void) => void
}

const PENDING_CARD_SELECTOR: string = '.codecard--snippet[data-highlight="pending"]'
/** Toggles copied from the replaced card (snippetViewState.ts writes them). */
const VIEW_ATTRIBUTES: readonly string[] = ['data-line-numbers', 'data-wrap', 'data-collapsed']

export class HighlightRepaint {
  private readonly highlighter: CodeHighlighter
  private readonly root: ParentNode
  private readonly renderSnippetCard: HighlightRepaintOptions['renderSnippetCard']
  private readonly applyLateChange: (change: () => void) => void
  private readonly stopListening: () => void

  constructor({ highlighter, root, renderSnippetCard, applyLateChange = (change: () => void): void => change() }: HighlightRepaintOptions) {
    this.highlighter = highlighter
    this.root = root
    this.renderSnippetCard = renderSnippetCard
    this.applyLateChange = applyLateChange
    this.stopListening = highlighter.onFilled(({ contentKey }: { readonly contentKey: string }): void => this.repaintFilledKey({ contentKey }))
  }

  /** Swap every pending card whose colours are cached, and queue a highlight for each one that is not. */
  repaintReadyCards(): void {
    for (const card of this.pendingCards()) {
      const snippet: CardSnippet = snippetOf({ card })
      const outcome: HighlightOutcome | null = this.highlighter.highlightNow(snippet.request)
      if (outcome === null) void this.highlighter.highlight(snippet.request)
      else this.replaceCard({ card, snippet })
    }
  }

  /** Stop listening for fills. */
  dispose(): void {
    this.stopListening()
  }

  private repaintFilledKey({ contentKey }: { readonly contentKey: string }): void {
    const cards: HTMLElement[] = this.pendingCards().filter((card: HTMLElement): boolean => card.dataset.snippetKey === contentKey)
    if (cards.length === 0) return
    this.applyLateChange((): void => {
      for (const card of cards) this.replaceCard({ card, snippet: snippetOf({ card }) })
    })
  }

  private pendingCards(): HTMLElement[] {
    return [...this.root.querySelectorAll<HTMLElement>(PENDING_CARD_SELECTOR)]
  }

  private replaceCard({ card, snippet }: { readonly card: HTMLElement; readonly snippet: CardSnippet }): void {
    const template: HTMLTemplateElement = document.createElement('template')
    // Safe: renderSnippetCard returns sanitized HTML whose text is escaped.
    template.innerHTML = this.renderSnippetCard({ code: snippet.request.code, info: snippet.info })
    const nextCard: Element | null = template.content.firstElementChild
    if (nextCard === null) return
    copyViewAttributes({ from: card, to: nextCard })
    card.replaceWith(nextCard)
  }
}

interface CardSnippet {
  readonly info: string
  readonly request: { readonly code: string; readonly languageName: string | null }
}

function snippetOf({ card }: { readonly card: HTMLElement }): CardSnippet {
  const info: string = card.dataset.fenceInfo ?? ''
  const code: string = card.querySelector('code')?.textContent ?? ''
  return { info, request: { code, languageName: parseFenceInfo({ text: info }).languageName } }
}

function copyViewAttributes({ from, to }: { readonly from: Element; readonly to: Element }): void {
  for (const name of VIEW_ATTRIBUTES) {
    const value: string | null = from.getAttribute(name)
    if (value !== null && to.hasAttribute(name)) to.setAttribute(name, value)
  }
}
