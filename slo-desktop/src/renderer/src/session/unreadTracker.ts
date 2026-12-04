/**
 * What the user has seen of each tab (114 §5.4). A followed tab is measured by its transcript's last applied
 * sequence; a tab that is not followed by its session's `updatedAt` from the 5-second list. Memory only, for
 * the window's life.
 */

/** How far a tab has got, as far as this window can tell. */
export interface TabActivityMarker {
  /** The transcript's last applied sequence while the tab is followed; null while it is not. */
  readonly sequence: number | null
  /** The session's `updatedAt` from the latest list (UTC ISO-8601). */
  readonly updatedAt: string
}

/** What the user last saw of one tab. */
interface SeenMarker {
  readonly sequence: number
  /** Null until a list value was recorded for the tab. */
  readonly updatedAt: string | null
}

export class UnreadTracker {
  /** By `sessionKeyOf`. A tab without an entry has never been shown. */
  private readonly seenBySessionKey: Map<string, SeenMarker> = new Map()

  /**
   * Record that the user is looking at the tab now, which clears its dot.
   *
   * @param {object} input - The tab and how far it has got.
   * @param {string} input.sessionKey - `sessionKeyOf` of the tab's session.
   * @param {TabActivityMarker} input.marker - The tab's current marker.
   */
  markSeen({ sessionKey, marker }: { readonly sessionKey: string; readonly marker: TabActivityMarker }): void {
    const previous: SeenMarker | undefined = this.seenBySessionKey.get(sessionKey)
    this.seenBySessionKey.set(sessionKey, { sequence: marker.sequence ?? previous?.sequence ?? 0, updatedAt: marker.updatedAt })
  }

  /**
   * Tell whether the tab shows the unread dot.
   *
   * A followed tab is unread when its sequence passed what the user saw (a tab never shown has seen 0, so it is
   * unread only once it has output). A tab that is not followed is unread when its `updatedAt` passed the value
   * recorded for it; the first list value seen for such a tab is recorded as its baseline, so a stopped tab is not
   * unread merely because it exists.
   *
   * @param {object} input - The tab, its marker and whether it is the viewed tab.
   * @param {string} input.sessionKey - `sessionKeyOf` of the tab's session.
   * @param {TabActivityMarker} input.marker - The tab's current marker.
   * @param {boolean} input.isActive - True for the viewed tab, which is always seen.
   * @returns {boolean} True when the tab has output the user has not seen.
   */
  hasUnread({
    sessionKey,
    marker,
    isActive
  }: {
    readonly sessionKey: string
    readonly marker: TabActivityMarker
    readonly isActive: boolean
  }): boolean {
    if (isActive) return false
    const seen: SeenMarker | undefined = this.seenBySessionKey.get(sessionKey)
    if (marker.sequence !== null) return marker.sequence > (seen?.sequence ?? 0)
    if (seen?.updatedAt === undefined || seen.updatedAt === null) {
      this.seenBySessionKey.set(sessionKey, { sequence: seen?.sequence ?? 0, updatedAt: marker.updatedAt })
      return false
    }
    return Date.parse(marker.updatedAt) > Date.parse(seen.updatedAt)
  }
}
