import { cyrb53 } from '../highlighter/highlightCache'
import type { HighlightRequest } from '../highlighter/types'
import type { DiffDocument } from './diffDocument'

/**
 * The documents behind the diff cards on screen (114 §4.4), replacing 113.a.2.10's `rawDiffs`. A card carries only
 * its `data-diff-key`; Copy, a layout switch and a repaint find the document here. The chat rebuilds on every
 * streamed piece, so the registry also keeps each document's last drawn HTML per view, which makes a rebuild of an
 * unchanged diff a lookup instead of a parse and a render.
 */

export interface DiffDocumentEntry {
  readonly diffKey: string
  readonly document: DiffDocument
  /** Blocks this diff still waits for; set by each render. Empty once every colour is drawn. */
  pendingRequests: readonly HighlightRequest[]
}

export interface GetOrCreateDiffDocumentOptions {
  /** The whole input the document is built from, such as the fence text or the tool change as JSON. */
  readonly input: string
  /** Builds the document on a miss. */
  readonly buildDocument: () => DiffDocument
}

/** How many documents stay available (114 §2.4). */
export const DIFF_DOCUMENT_LIMIT: number = 60
/** Drawn HTML kept per document: one per view a user switched between. */
const HTML_PER_DOCUMENT_LIMIT: number = 4

interface StoredEntry {
  readonly input: string
  readonly entry: DiffDocumentEntry
  readonly htmlByView: Map<string, string>
}

export class DiffDocumentRegistry {
  private readonly storedByKey: Map<string, StoredEntry> = new Map<string, StoredEntry>()

  /**
   * The entry for an input, building its document once.
   *
   * @returns {DiffDocumentEntry} The entry; its `diffKey` is 16 hex characters, safe as an attribute value.
   */
  getOrCreate({ input, buildDocument }: GetOrCreateDiffDocumentOptions): DiffDocumentEntry {
    const diffKey: string = diffKeyOf({ input })
    const stored: StoredEntry | undefined = this.storedByKey.get(diffKey)
    // A key is only a hash: the input is compared, so a collision rebuilds instead of showing another diff.
    if (stored !== undefined && stored.input === input) return this.touch({ diffKey, stored }).entry
    const created: StoredEntry = { input, entry: { diffKey, document: buildDocument(), pendingRequests: [] }, htmlByView: new Map<string, string>() }
    this.touch({ diffKey, stored: created })
    return created.entry
  }

  /** The entry of a card's key, or null when it was never registered or has been dropped. */
  find({ diffKey }: { readonly diffKey: string }): DiffDocumentEntry | null {
    const stored: StoredEntry | undefined = this.storedByKey.get(diffKey)
    return stored === undefined ? null : this.touch({ diffKey, stored }).entry
  }

  /** The HTML last drawn for a view of this diff, or null. */
  findHtml({ diffKey, viewKey }: { readonly diffKey: string; readonly viewKey: string }): string | null {
    return this.storedByKey.get(diffKey)?.htmlByView.get(viewKey) ?? null
  }

  /** Keep the HTML of a fully coloured view. */
  saveHtml({ diffKey, viewKey, html }: { readonly diffKey: string; readonly viewKey: string; readonly html: string }): void {
    const htmlByView: Map<string, string> | undefined = this.storedByKey.get(diffKey)?.htmlByView
    if (htmlByView === undefined) return
    htmlByView.delete(viewKey)
    htmlByView.set(viewKey, html)
    const oldestView: string | undefined = htmlByView.size > HTML_PER_DOCUMENT_LIMIT ? htmlByView.keys().next().value : undefined
    if (oldestView !== undefined) htmlByView.delete(oldestView)
  }

  private touch({ diffKey, stored }: { readonly diffKey: string; readonly stored: StoredEntry }): StoredEntry {
    this.storedByKey.delete(diffKey)
    this.storedByKey.set(diffKey, stored)
    const oldestKey: string | undefined = this.storedByKey.size > DIFF_DOCUMENT_LIMIT ? this.storedByKey.keys().next().value : undefined
    if (oldestKey !== undefined) this.storedByKey.delete(oldestKey)
    return stored
  }
}

function diffKeyOf({ input }: { readonly input: string }): string {
  return cyrb53(input).padStart(16, '0')
}
