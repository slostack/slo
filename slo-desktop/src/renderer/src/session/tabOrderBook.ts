/**
 * First-seen tab order per root session (114 §5.2 rule 4). Tabs never re-sort by activity, so a tab does not
 * jump while the user reaches for it. The book lives as long as the window; it is memory only.
 */
export class TabOrderBook {
  /** Root key → session ids in the order they were first seen. Ids are only appended. */
  private readonly orderByRootKey: Map<string, string[]> = new Map()

  /**
   * Return the ids of one root's tabs in first-seen order, recording newcomers.
   *
   * Ids seen before keep their place; ids new to this root are appended in the order given. Ids seen before
   * but absent now are left out of the result and keep their place for when they return.
   *
   * @param {object} input - The root and its current tab ids.
   * @param {string} input.rootKey - `sessionKeyOf` of the root session.
   * @param {readonly string[]} input.sessionIds - The current tab ids, newcomers in the order they should append.
   * @returns {string[]} The current ids, in first-seen order.
   */
  orderOf({ rootKey, sessionIds }: { readonly rootKey: string; readonly sessionIds: readonly string[] }): string[] {
    const knownIds: string[] = this.orderByRootKey.get(rootKey) ?? []
    const knownIdSet: ReadonlySet<string> = new Set(knownIds)
    const order: string[] = [...knownIds, ...sessionIds.filter((sessionId: string): boolean => !knownIdSet.has(sessionId))]
    this.orderByRootKey.set(rootKey, order)
    const currentIds: ReadonlySet<string> = new Set(sessionIds)
    return order.filter((sessionId: string): boolean => currentIds.has(sessionId))
  }
}
