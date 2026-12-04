import type { ChatActionContext, ChatActionRegistry } from '../chatActionRegistry'

/** Session header actions (113.a.2.7 §6) and the spawn chip's tab jump (114 §5.7). */

export interface RegisterSessionActionsOptions {
  readonly registry: ChatActionRegistry
  /** Copies the open session's id and shows the outcome in the header. Owned by `ChatView`, which draws the header. */
  readonly copySessionId: () => Promise<void>
  /** Shows the tab of a session of the open root. Owned by `DesktopApp`, which owns the tabs. */
  readonly openSessionTab: (input: { readonly sessionId: string }) => void
}

/** Register the session actions on the chat's registry. */
export function registerSessionActions({ registry, copySessionId, openSessionTab }: RegisterSessionActionsOptions): void {
  registry.register({ action: 'copy-session-id', handler: (): Promise<void> => copySessionId() })
  registry.register({
    action: 'open-session-tab',
    handler: ({ trigger, event }: ChatActionContext): void => {
      // The chip sits in a tool row's <summary> (114.b.D), where a click would also fold or unfold the row.
      event.preventDefault()
      const sessionId: string | undefined = trigger.dataset.sessionId
      if (sessionId !== undefined) openSessionTab({ sessionId })
    }
  })
}
