import type { ChatActionRegistry } from '../chatActionRegistry'

/** Session header actions (113.a.2.7 §6). */

export interface RegisterSessionActionsOptions {
  readonly registry: ChatActionRegistry
  /** Copies the open session's id and shows the outcome in the header. Owned by `ChatView`, which draws the header. */
  readonly copySessionId: () => Promise<void>
}

/** Register the session header actions on the chat's registry. */
export function registerSessionActions({ registry, copySessionId }: RegisterSessionActionsOptions): void {
  registry.register({ action: 'copy-session-id', handler: (): Promise<void> => copySessionId() })
}
