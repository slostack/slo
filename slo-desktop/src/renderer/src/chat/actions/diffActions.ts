import type { DiffCardController } from '../../markdown/diff/diffCardController'
import type { ChatActionContext, ChatActionRegistry } from '../chatActionRegistry'
import { copyCardText, type CopyText } from './cardCopy'

/**
 * Diff card actions (113.a.2.10 §4, 114 §4.4): Copy the diff or one file, show a file Split or Unified, expand a folded
 * run, collapse a file, and show all lines of a folded tool-row diff. Each re-renders only its own card.
 */

export interface RegisterDiffActionsOptions {
  readonly registry: ChatActionRegistry
  readonly copyText: CopyText
  /** Owns the chat's diff cards: their documents and the user's choices. */
  readonly diffCards: DiffCardController
}

/** Register the diff card actions on the chat's registry. */
export function registerDiffActions({ registry, copyText, diffCards }: RegisterDiffActionsOptions): void {
  registry.register({
    action: 'copy-diff',
    // A diff that is no longer kept counts as a failed copy.
    handler: ({ trigger }: ChatActionContext): Promise<void> =>
      copyCardText({ button: trigger, text: diffCards.unifiedTextOf({ element: trigger }), copyText })
  })
  registry.register({ action: 'diff-layout', handler: ({ trigger }: ChatActionContext): void => diffCards.switchLayout({ button: trigger }) })
  registry.register({ action: 'expand-region', handler: ({ trigger }: ChatActionContext): void => diffCards.toggleRegion({ button: trigger }) })
  registry.register({ action: 'toggle-file', handler: ({ trigger }: ChatActionContext): void => diffCards.toggleFile({ button: trigger }) })
  registry.register({ action: 'expand-diff', handler: ({ trigger }: ChatActionContext): void => diffCards.showAllLines({ button: trigger }) })
}
