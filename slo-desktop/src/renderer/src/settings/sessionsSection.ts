import type { LocalSessionSummary, SloDesktopBridge } from '../../../shared/contract'
import { describeError } from '../app/bridgeErrors'
import { buildElement } from '../dom/buildElement'
import { describeSessionState } from '../sidebar/sessionSidebar'
import type { ReportStatus, SettingsNode, SettingsSection } from './settingsSection'

/** What the Sessions section needs: the hidden list to read, and the owner of Restore (`DesktopApp`). */
export interface SessionsSectionOptions {
  /** The catalog's hidden, still-stopped local sessions (113.a.2.3 §6.4). */
  readonly bridge: Pick<SloDesktopBridge, 'listHiddenSessions'>
  /**
   * Restores a hidden local session. The owner unhides it, refreshes the sidebar and reports a refusal itself, so it
   * never rejects; the section reads the list again afterwards either way.
   */
  readonly restoreHiddenSession: (input: { readonly sessionId: string }) => Promise<void>
  readonly report: ReportStatus
}

/**
 * The Sessions section of the Settings page (114.b.S): the hidden sessions of this computer, each with **Restore**.
 * It replaces the sidebar's **Show hidden** toggle and list (113.a.2.3 §6.4); **Hide** stays on the sidebar row.
 * Hidden sessions are local only, so the section ignores the node picker.
 */
export class SessionsSection implements SettingsSection {
  readonly element: HTMLElement
  private readonly options: SessionsSectionOptions
  private readonly listElement: HTMLElement = buildElement({ tagName: 'ul', className: 'hidden-sessions' })

  constructor(options: SessionsSectionOptions) {
    this.options = options
    this.element = buildElement({
      tagName: 'section',
      className: 'settings-panel',
      attributes: { 'aria-label': 'Hidden sessions' },
      children: [
        buildElement({ tagName: 'h2', className: 'settings-heading', text: 'Hidden sessions' }),
        buildElement({
          tagName: 'p',
          className: 'settings-intro',
          text: 'Stopped sessions on this computer that you hid from the sidebar. Restore puts one back in the sidebar.'
        }),
        this.listElement
      ]
    })
    this.element.addEventListener('click', (event: MouseEvent): void => this.restoreClickedSession({ event }))
  }

  /** Reads the hidden list again; hidden sessions are local, whatever node the page shows. */
  async showNode(_options: { readonly node: SettingsNode }): Promise<void> {
    await this.reloadHiddenSessions()
  }

  /** Draws the catalog's hidden list. A failed read empties the list and says why in the status line. */
  private async reloadHiddenSessions(): Promise<void> {
    try {
      const hiddenSessions: readonly LocalSessionSummary[] = await this.options.bridge.listHiddenSessions()
      this.listElement.replaceChildren(...buildHiddenSessionItems({ hiddenSessions }))
    } catch (error: unknown) {
      this.listElement.replaceChildren()
      this.options.report({ message: `Could not read hidden sessions: ${describeError(error)}` })
    }
  }

  private restoreClickedSession({ event }: { readonly event: MouseEvent }): void {
    const target: Element | null = event.target instanceof Element ? event.target : null
    const sessionId: string | undefined = target?.closest<HTMLElement>('button[data-hidden-action="restore"]')?.dataset.sessionId
    if (sessionId === undefined) return
    void this.restoreHiddenSession({ sessionId })
  }

  private async restoreHiddenSession({ sessionId }: { readonly sessionId: string }): Promise<void> {
    await this.options.restoreHiddenSession({ sessionId })
    await this.reloadHiddenSessions()
  }
}

/** One item per hidden session (label, state, Restore), or the empty note. */
function buildHiddenSessionItems({ hiddenSessions }: { readonly hiddenSessions: readonly LocalSessionSummary[] }): HTMLElement[] {
  if (hiddenSessions.length === 0) return [buildElement({ tagName: 'li', className: 'hidden-sessions__empty', text: 'No hidden sessions.' })]
  return hiddenSessions.map((session: LocalSessionSummary): HTMLElement => buildHiddenSessionItem({ session }))
}

function buildHiddenSessionItem({ session }: { readonly session: LocalSessionSummary }): HTMLElement {
  return buildElement({
    tagName: 'li',
    className: 'hidden-session',
    children: [
      buildElement({ tagName: 'span', className: 'hidden-session__title', text: session.label, attributes: { title: session.projectPath } }),
      buildElement({ tagName: 'span', className: 'hidden-session__state', text: describeSessionState({ session }) }),
      buildElement({
        tagName: 'button',
        className: 'btn',
        text: 'Restore',
        attributes: { type: 'button', 'data-hidden-action': 'restore', 'data-session-id': session.sessionId, 'aria-label': `Restore ${session.label}` }
      })
    ]
  })
}
