import { LOCAL_NODE_ID, type SidebarSession } from '../../../shared/contract'
import { buildElement } from '../dom/buildElement'

export interface ChatActionsOptions {
  readonly onResume: () => void
  readonly onStop: () => void
}

export interface ChatActionsState {
  readonly session: SidebarSession | null
  /** True while a send, resume or stop for this session is in flight. */
  readonly isBusy: boolean
  /**
   * True while a sub-agent tab is viewed (114 §5.6). Neither button shows: Resume would restart the child outside
   * its orchestrator, and no sub-agent is hosted by this desktop.
   */
  readonly isSubAgentTab: boolean
}

/**
 * Header actions for the selected session (113.a.2.4 §6.5): **Resume** for a stopped session on this
 * computer, and **Stop session** only for a session this desktop hosts. Both hide in a sub-agent tab (114 §5.6). A stopped remote session has
 * neither (113.a.2.9 §7.3). `ChatView` rebuilds its header on every render, so these actions live in
 * their own element beside the header.
 */
export class ChatActions {
  readonly element: HTMLElement
  private readonly resumeButton: HTMLButtonElement
  private readonly stopButton: HTMLButtonElement

  constructor({ onResume, onStop }: ChatActionsOptions) {
    this.resumeButton = buildElement({
      tagName: 'button',
      className: 'btn',
      attributes: { type: 'button' },
      text: 'Resume'
    })
    this.stopButton = buildElement({
      tagName: 'button',
      className: 'btn',
      attributes: { type: 'button' },
      text: 'Stop session'
    })
    this.resumeButton.addEventListener('click', (): void => onResume())
    this.stopButton.addEventListener('click', (): void => onStop())
    this.element = buildElement({
      tagName: 'div',
      className: 'chat-actions',
      children: [this.resumeButton, this.stopButton]
    })
    this.element.hidden = true
  }

  render({ state }: { readonly state: ChatActionsState }): void {
    const isResumable: boolean = !state.isSubAgentTab && isResumableSession({ session: state.session })
    const isHostedHere: boolean = !state.isSubAgentTab && state.session?.hostedByThisDesktop === true
    this.resumeButton.hidden = !isResumable
    this.resumeButton.disabled = state.isBusy
    this.stopButton.hidden = !isHostedHere
    this.stopButton.disabled = state.isBusy
    this.element.hidden = !isResumable && !isHostedHere
  }
}

/** Only a stopped session on this computer can be resumed from here (113.a.2.9 §2.2). */
function isResumableSession({ session }: { readonly session: SidebarSession | null }): boolean {
  return session !== null && session.availability === 'stopped' && session.nodeId === LOCAL_NODE_ID
}
