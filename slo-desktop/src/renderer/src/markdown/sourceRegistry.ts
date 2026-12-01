/**
 * Keeps fence sources out of the rendered HTML (113.a.2.10 §3, §4). The HTML carries a short key, and the
 * code that draws a diagram or copies a diff reads the source back with it. The chat caches and re-inserts
 * its HTML on every change, so a source written into an attribute would be parsed and sanitized each time.
 */

export interface SourceRegistryOptions {
  /** How many sources stay registered. The least recently used is dropped first. */
  readonly capacity: number
}

/** A bounded map from source key to source. A read counts as a use, so a source in use is not the one dropped. */
export class SourceRegistry {
  private readonly sourceByKey: Map<string, string> = new Map<string, string>()
  private readonly capacity: number

  constructor({ capacity }: SourceRegistryOptions) {
    this.capacity = capacity
  }

  /**
   * Stores the source and returns its key. The same source always gets the same key.
   *
   * @param {string} options.source - The fence body to keep.
   * @returns {string} The key to write into the HTML: 16 hex characters.
   */
  register({ source }: { readonly source: string }): string {
    const key: string = sourceKeyOf({ source })
    this.sourceByKey.delete(key)
    this.sourceByKey.set(key, source)
    if (this.sourceByKey.size > this.capacity) this.dropLeastRecentlyUsed()
    return key
  }

  /** The source for a key, or null when the key is unknown or its source was dropped. */
  sourceFor({ key }: { readonly key: string }): string | null {
    const source: string | undefined = this.sourceByKey.get(key)
    if (source === undefined) return null
    this.sourceByKey.delete(key)
    this.sourceByKey.set(key, source)
    return source
  }

  private dropLeastRecentlyUsed(): void {
    // A Map iterates in insertion order, and every use re-inserts its key, so the first key is the oldest.
    const oldestKey: string | undefined = this.sourceByKey.keys().next().value
    if (oldestKey !== undefined) this.sourceByKey.delete(oldestKey)
  }
}

/** A 64-bit key from two 32-bit hashes. The key is hex, so it is safe as an attribute value. */
function sourceKeyOf({ source }: { readonly source: string }): string {
  let fnv: number = 0x811c9dc5
  let djb: number = 5381
  for (let index: number = 0; index < source.length; index += 1) {
    const code: number = source.charCodeAt(index)
    fnv = Math.imul(fnv ^ code, 0x01000193)
    djb = Math.imul(djb, 33) ^ code
  }
  return toHex32({ value: fnv }) + toHex32({ value: djb })
}

function toHex32({ value }: { readonly value: number }): string {
  return (value >>> 0).toString(16).padStart(8, '0')
}
