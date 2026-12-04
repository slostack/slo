import { rawDiffFor, toggleDiffLayout } from '../../markdown/codeDiff'
import type { ChatActionContext, ChatActionRegistry } from '../chatActionRegistry'
import { copyCardText, type CopyText } from './cardCopy'

/** Diff card actions (113.a.2.10 §4): Copy the raw diff, and switch between Split and Unified. */

export interface RegisterDiffActionsOptions {
  readonly registry: ChatActionRegistry
  readonly copyText: CopyText
}

/** Register the diff card actions on the chat's registry. */
export function registerDiffActions({ registry, copyText }: RegisterDiffActionsOptions): void {
  registry.register({
    action: 'copy-diff',
    // A diff that is no longer kept counts as a failed copy.
    handler: ({ trigger }: ChatActionContext): Promise<void> => copyCardText({ button: trigger, text: rawDiffFor({ button: trigger }), copyText })
  })
  registry.register({ action: 'diff-layout', handler: ({ trigger }: ChatActionContext): void => toggleDiffLayout({ button: trigger }) })
}
