import createDOMPurify, { type DOMPurify } from 'dompurify'
import type { CodeHighlighter, HighlightFilledEvent, HighlightRequest } from '../highlighter/types'
import { toUnifiedFileText, toUnifiedText, type DiffDocument } from './diffDocument'
import { DiffDocumentRegistry, type DiffDocumentEntry } from './diffDocumentRegistry'
import { DIFF_KEY_ATTRIBUTE, DIFF_VIEW_ATTRIBUTE, renderDiffHtml, viewKeyOf, type RenderedDiffCard } from './renderDiffHtml'
import { DIFF_LAYOUTS, DiffViewStateStore, type DiffLayout, type DiffViewState } from './diffViewState'

/**
 * Diff cards in the chat (114 §4.4). `renderDiffCardHtml` draws a card for a fence or a tool row; `DiffCardController`
 * owns the cards under one root after that: it switches a card's layout, expands folds, collapses files and paints
 * colours that arrive late, each by re-rendering only that card from its registered document.
 *
 * The window has one registry and one view state store (one chat, as with `markdownCodeHighlighter`), so a diff
 * keeps its key, its document and the user's choices across chat rebuilds.
 */

/** The window's diff documents. */
export const chatDiffDocuments: DiffDocumentRegistry = new DiffDocumentRegistry()
/** The window's diff view choices; reads the default layout from `localStorage` once. */
export const chatDiffViewStates: DiffViewStateStore = new DiffViewStateStore()

export interface RenderDiffCardOptions {
  /** The whole input the document is built from; equal inputs share one card key. */
  readonly input: string
  readonly buildDocument: () => DiffDocument
  readonly highlighter: CodeHighlighter
  /** Defaults to the window's registry and store; tests pass their own. */
  readonly documents?: DiffDocumentRegistry
  readonly viewStates?: DiffViewStateStore
  /** 114.a.6: the viewed session's worktree, for the editor buttons (`renderDiffHtml`). Null shows none. */
  readonly worktreePath?: string | null
}

/**
 * Draw a diff card in the view the user last chose for it, sanitized. Colours not cached yet are queued once; the
 * card is drawn plain with `data-highlight="pending"` and repainted by the controller when they fill.
 *
 * @returns {string} Sanitized card HTML.
 */
export function renderDiffCardHtml({
  input,
  buildDocument,
  highlighter,
  documents = chatDiffDocuments,
  viewStates = chatDiffViewStates,
  worktreePath = null
}: RenderDiffCardOptions): string {
  const entry: DiffDocumentEntry = documents.getOrCreate({ input, buildDocument })
  return drawEntry({ entry, highlighter, documents, viewStates, worktreePath })
}

export interface DiffCardControllerOptions {
  /** The element whose diff cards this controller owns, such as the chat column. */
  readonly root: ParentNode
  readonly highlighter: CodeHighlighter
  /** Runs a change made between renders, so the owner can keep its scroll position. Defaults to running it. */
  readonly applyLateChange?: (change: () => void) => void
  readonly documents?: DiffDocumentRegistry
  readonly viewStates?: DiffViewStateStore
  /** 114.a.6: the worktree the chat shows now, read at every redraw so the editor buttons match it. Defaults to none. */
  readonly worktreePathOf?: () => string | null
}

const DIFF_CARD_SELECTOR: string = '.codecard--diff'
const DIFF_FILE_SELECTOR: string = '.diff-file'

export class DiffCardController {
  private readonly root: ParentNode
  private readonly highlighter: CodeHighlighter
  private readonly applyLateChange: (change: () => void) => void
  private readonly documents: DiffDocumentRegistry
  private readonly viewStates: DiffViewStateStore
  private readonly worktreePathOf: () => string | null
  private readonly stopListening: () => void
  /** Content keys filled since the last repaint; repaints are batched per microtask. */
  private readonly filledKeys: Set<string> = new Set<string>()

  constructor({
    root,
    highlighter,
    applyLateChange = (change: () => void): void => change(),
    documents = chatDiffDocuments,
    viewStates = chatDiffViewStates,
    worktreePathOf = (): null => null
  }: DiffCardControllerOptions) {
    this.root = root
    this.highlighter = highlighter
    this.applyLateChange = applyLateChange
    this.documents = documents
    this.viewStates = viewStates
    this.worktreePathOf = worktreePathOf
    this.stopListening = highlighter.onFilled((event: HighlightFilledEvent): void => this.queueRepaint({ contentKey: event.contentKey }))
  }

  /**
   * Bring every card under the root to its current view after the chat rebuilt from cached HTML: a card drawn for
   * an older view (the user switched it since) or drawn plain while its colours have since arrived is re-rendered.
   */
  restore(): void {
    for (const card of this.cards()) {
      const entry: DiffDocumentEntry | null = this.entryOf({ card })
      if (entry !== null && this.isStale({ card, entry })) this.redraw({ card, entry })
    }
  }

  /**
   * Show the file of the pressed button in the button's layout (`data-layout`); only that card is re-rendered, and
   * the layout becomes the default for diffs drawn from now on.
   *
   * @param {HTMLElement} options.button - The Unified or Split button of a file section.
   */
  switchLayout({ button }: { readonly button: HTMLElement }): void {
    const fileKey: string | undefined = button.closest<HTMLElement>(DIFF_FILE_SELECTOR)?.dataset.fileIndex
    const layout: DiffLayout | null = layoutOf({ value: button.dataset.layout })
    if (fileKey === undefined || layout === null) return
    this.changeCard({ trigger: button, change: ({ diffKey, document }) => this.viewStates.setFileLayout({ diffKey, document, fileKey, layout }) })
  }

  /** Expand the folded run of the pressed row, or fold it again. */
  toggleRegion({ button }: { readonly button: HTMLElement }): void {
    const regionKey: string | undefined = button.dataset.region
    if (regionKey === undefined) return
    this.changeCard({ trigger: button, change: ({ diffKey, document }) => this.viewStates.toggleRegion({ diffKey, document, regionKey }) })
  }

  /** Collapse the file of the pressed button to its header, or open it again. */
  toggleFile({ button }: { readonly button: HTMLElement }): void {
    const fileKey: string | undefined = button.closest<HTMLElement>(DIFF_FILE_SELECTOR)?.dataset.fileIndex
    if (fileKey === undefined) return
    this.changeCard({ trigger: button, change: ({ diffKey, document }) => this.viewStates.toggleFile({ diffKey, document, fileKey }) })
  }

  /** Unfold a tool row's diff past its first lines. */
  showAllLines({ button }: { readonly button: HTMLElement }): void {
    this.changeCard({ trigger: button, change: ({ diffKey, document }) => this.viewStates.showAllLines({ diffKey, document }) })
  }

  /**
   * The unified text Copy takes for the element: its file's when it sits in a file section, else the whole card's.
   *
   * @returns {string | null} The text; null outside a card or when the document is no longer kept.
   */
  unifiedTextOf({ element }: { readonly element: HTMLElement }): string | null {
    const card: HTMLElement | null = element.closest<HTMLElement>(DIFF_CARD_SELECTOR)
    const entry: DiffDocumentEntry | null = card === null ? null : this.entryOf({ card })
    if (entry === null) return null
    const fileIndex: string | undefined = element.closest<HTMLElement>(DIFF_FILE_SELECTOR)?.dataset.fileIndex
    return fileIndex === undefined ? toUnifiedText({ document: entry.document }) : toUnifiedFileText({ document: entry.document, fileIndex: Number(fileIndex) })
  }

  /** Stop listening for colour fills. */
  dispose(): void {
    this.stopListening()
  }

  private changeCard({
    trigger,
    change
  }: {
    readonly trigger: HTMLElement
    readonly change: (entry: { readonly diffKey: string; readonly document: DiffDocument }) => void
  }): void {
    const card: HTMLElement | null = trigger.closest<HTMLElement>(DIFF_CARD_SELECTOR)
    const entry: DiffDocumentEntry | null = card === null ? null : this.entryOf({ card })
    if (card === null || entry === null) return
    change({ diffKey: entry.diffKey, document: entry.document })
    this.redraw({ card, entry })
  }

  private queueRepaint({ contentKey }: { readonly contentKey: string }): void {
    if (this.filledKeys.size === 0) queueMicrotask((): void => this.repaintFilledCards())
    this.filledKeys.add(contentKey)
  }

  private repaintFilledCards(): void {
    const filledKeys: Set<string> = new Set<string>(this.filledKeys)
    this.filledKeys.clear()
    const repaints: Array<{ readonly card: HTMLElement; readonly entry: DiffDocumentEntry }> = this.cards().flatMap((card: HTMLElement) => {
      const entry: DiffDocumentEntry | null = card.dataset.highlight === 'pending' ? this.entryOf({ card }) : null
      return entry !== null && this.waitsForAny({ entry, contentKeys: filledKeys }) ? [{ card, entry }] : []
    })
    if (repaints.length === 0) return
    this.applyLateChange((): void => {
      for (const repaint of repaints) this.redraw(repaint)
    })
  }

  private waitsForAny({ entry, contentKeys }: { readonly entry: DiffDocumentEntry; readonly contentKeys: ReadonlySet<string> }): boolean {
    return entry.pendingRequests.some((request: HighlightRequest): boolean => contentKeys.has(this.highlighter.contentKeyOf(request)))
  }

  private isStale({ card, entry }: { readonly card: HTMLElement; readonly entry: DiffDocumentEntry }): boolean {
    const viewState: DiffViewState = this.viewStates.stateFor({ diffKey: entry.diffKey, document: entry.document })
    const viewKey: string = viewKeyOf({ viewState, worktreePath: this.worktreePathOf() })
    if (card.getAttribute(DIFF_VIEW_ATTRIBUTE) !== viewKey) return true
    if (card.dataset.highlight !== 'pending') return false
    return entry.pendingRequests.some((request: HighlightRequest): boolean => this.highlighter.highlightNow(request) !== null)
  }

  private redraw({ card, entry }: { readonly card: HTMLElement; readonly entry: DiffDocumentEntry }): void {
    const template: HTMLTemplateElement = document.createElement('template')
    // Safe: drawEntry returns sanitized HTML whose text is escaped.
    template.innerHTML = drawEntry({
      entry,
      highlighter: this.highlighter,
      documents: this.documents,
      viewStates: this.viewStates,
      worktreePath: this.worktreePathOf()
    })
    const nextCard: Element | null = template.content.firstElementChild
    if (nextCard !== null) card.replaceWith(nextCard)
  }

  private entryOf({ card }: { readonly card: HTMLElement }): DiffDocumentEntry | null {
    const diffKey: string | null = card.getAttribute(DIFF_KEY_ATTRIBUTE)
    return diffKey === null ? null : this.documents.find({ diffKey })
  }

  private cards(): HTMLElement[] {
    return [...this.root.querySelectorAll<HTMLElement>(DIFF_CARD_SELECTOR)]
  }
}

/** The layout a button names, or null for a value that is not one. */
function layoutOf({ value }: { readonly value: string | undefined }): DiffLayout | null {
  return DIFF_LAYOUTS.find((layout: DiffLayout): boolean => layout === value) ?? null
}

/** This module's own DOMPurify; diff HTML has no links, so it needs none of the Markdown hooks. */
const diffPurifier: DOMPurify = createDOMPurify(window)

/** Draw an entry in its current view, from the HTML cache when that view was drawn fully coloured before. */
function drawEntry({
  entry,
  highlighter,
  documents,
  viewStates,
  worktreePath
}: {
  readonly entry: DiffDocumentEntry
  readonly highlighter: CodeHighlighter
  readonly documents: DiffDocumentRegistry
  readonly viewStates: DiffViewStateStore
  readonly worktreePath: string | null
}): string {
  const viewState: DiffViewState = viewStates.stateFor({ diffKey: entry.diffKey, document: entry.document })
  const viewKey: string = viewKeyOf({ viewState, worktreePath })
  const cachedHtml: string | null = documents.findHtml({ diffKey: entry.diffKey, viewKey })
  if (cachedHtml !== null) return cachedHtml
  const rendered: RenderedDiffCard = renderDiffHtml({ document: entry.document, highlighter, viewState, diffKey: entry.diffKey, worktreePath })
  const html: string = diffPurifier.sanitize(rendered.html)
  entry.pendingRequests = rendered.pendingRequests
  for (const request of rendered.pendingRequests) void highlighter.highlight(request)
  if (rendered.pendingRequests.length === 0) documents.saveHtml({ diffKey: entry.diffKey, viewKey, html })
  return html
}
