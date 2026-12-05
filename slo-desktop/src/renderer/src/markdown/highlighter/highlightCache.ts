import type { HighlightOutcome } from './types'

/**
 * The highlight cache (114 §2.4): finished outcomes by content key, least recently used dropped first.
 * A key is only a hash, so an entry keeps its source and a hit needs the same source: a hash collision can
 * cost a re-tokenise but never shows another snippet's text.
 */

export interface HighlightCacheOptions {
  /** Most entries kept. */
  readonly maxEntries: number
  /** Most source text kept, in UTF-16 bytes (two per code unit). */
  readonly maxSourceBytes: number
}

interface CacheEntry {
  readonly code: string
  readonly outcome: HighlightOutcome
}

const BYTES_PER_CODE_UNIT: number = 2

export class HighlightCache {
  private readonly entryByKey: Map<string, CacheEntry> = new Map<string, CacheEntry>()
  private readonly maxEntries: number
  private readonly maxSourceBytes: number
  /** Sum of `code.length * 2` over the kept entries. */
  private sourceBytes: number = 0

  constructor({ maxEntries, maxSourceBytes }: HighlightCacheOptions) {
    this.maxEntries = maxEntries
    this.maxSourceBytes = maxSourceBytes
  }

  /**
   * Get the outcome kept for this key and source, and mark it as recently used.
   *
   * @returns {HighlightOutcome | null} The outcome, or null when the key is absent or holds another source.
   */
  getOutcome({ key, code }: { readonly key: string; readonly code: string }): HighlightOutcome | null {
    const entry: CacheEntry | undefined = this.entryByKey.get(key)
    if (entry === undefined || entry.code !== code) return null
    this.entryByKey.delete(key)
    this.entryByKey.set(key, entry)
    return entry.outcome
  }

  /** Keep an outcome, replacing any entry under the same key, then drop the oldest entries over capacity. */
  saveOutcome({ key, code, outcome }: { readonly key: string; readonly code: string; readonly outcome: HighlightOutcome }): void {
    this.deleteEntry({ key })
    this.entryByKey.set(key, { code, outcome })
    this.sourceBytes += code.length * BYTES_PER_CODE_UNIT
    this.dropOldestOverCapacity()
  }

  private deleteEntry({ key }: { readonly key: string }): void {
    const entry: CacheEntry | undefined = this.entryByKey.get(key)
    if (entry === undefined) return
    this.entryByKey.delete(key)
    this.sourceBytes -= entry.code.length * BYTES_PER_CODE_UNIT
  }

  private dropOldestOverCapacity(): void {
    while (this.entryByKey.size > this.maxEntries || this.sourceBytes > this.maxSourceBytes) {
      const oldestKey: string | undefined = this.entryByKey.keys().next().value
      if (oldestKey === undefined) return
      this.deleteEntry({ key: oldestKey })
    }
  }
}

/**
 * cyrb53: a fast, synchronous, non-cryptographic 53-bit hash (SubtleCrypto is async and would break the
 * synchronous render). Public-domain algorithm by bryc.
 *
 * @returns {string} The hash as lower-case hex.
 */
export function cyrb53(text: string): string {
  let first: number = 0xdeadbeef
  let second: number = 0x41c6ce57
  for (let index = 0; index < text.length; index += 1) {
    const codeUnit: number = text.charCodeAt(index)
    first = Math.imul(first ^ codeUnit, 2654435761)
    second = Math.imul(second ^ codeUnit, 1597334677)
  }
  first = Math.imul(first ^ (first >>> 16), 2246822507) ^ Math.imul(second ^ (second >>> 13), 3266489909)
  second = Math.imul(second ^ (second >>> 16), 2246822507) ^ Math.imul(first ^ (first >>> 13), 3266489909)
  return (4294967296 * (2097151 & second) + (first >>> 0)).toString(16)
}
