/**
 * The chat's click seam (114 §3.5). Buttons and links in the chat name what they do with `data-action`; each
 * area registers its handlers from its own module (`chat/actions/*`), so slices add actions without editing
 * `ChatView`. A failing handler is reported by action name only: handlers may hold code or session text.
 */

export interface ChatActionContext {
  /** The element that carried `data-action`. */
  readonly trigger: HTMLElement
  /** The original click. */
  readonly event: MouseEvent
}

export type ChatActionHandler = (context: ChatActionContext) => void | Promise<void>

export interface RegisterChatActionOptions {
  readonly action: string
  readonly handler: ChatActionHandler
}

export class ChatActionRegistry {
  private readonly handlerByAction: Map<string, ChatActionHandler> = new Map<string, ChatActionHandler>()

  /**
   * Register the one handler for an action.
   *
   * @throws {Error} When the action already has a handler: two modules would otherwise fight over one button.
   */
  register({ action, handler }: RegisterChatActionOptions): void {
    if (this.handlerByAction.has(action)) throw new Error(`Chat action already registered: ${action}`)
    this.handlerByAction.set(action, handler)
  }

  /**
   * Run the handler of the nearest `[data-action]` element from the click target.
   *
   * @returns {boolean} True when a handler ran (even if it then failed); false when none matched.
   */
  dispatch({ event }: { readonly event: MouseEvent }): boolean {
    const target: EventTarget | null = event.target
    const trigger: HTMLElement | null = target instanceof Element ? target.closest<HTMLElement>('[data-action]') : null
    const action: string | undefined = trigger?.dataset.action
    const handler: ChatActionHandler | undefined = action === undefined ? undefined : this.handlerByAction.get(action)
    if (trigger === null || action === undefined || handler === undefined) return false
    runReportingFailure({ action, run: (): void | Promise<void> => handler({ trigger, event }) })
    return true
  }
}

function runReportingFailure({ action, run }: { readonly action: string; readonly run: () => void | Promise<void> }): void {
  const report = (): void => console.error('[slo-desktop] chat action failed', { action })
  try {
    void Promise.resolve(run()).catch(report)
  } catch {
    report()
  }
}
