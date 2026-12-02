import { buildElement } from '../dom/buildElement'

export interface HelperBannerOptions {
  readonly onReconnect: () => void
}

/** The "Slo helper stopped" banner with its Reconnect button. Hidden while the helper runs. */
export class HelperBanner {
  readonly element: HTMLElement
  private readonly detailElement: HTMLElement
  private readonly reconnectButton: HTMLButtonElement

  constructor({ onReconnect }: HelperBannerOptions) {
    this.detailElement = buildElement({ tagName: 'span', className: 'helper-banner__detail' })
    this.reconnectButton = buildElement({
      tagName: 'button',
      className: 'btn',
      attributes: { type: 'button' },
      text: 'Reconnect'
    })
    this.reconnectButton.addEventListener('click', (): void => onReconnect())
    this.element = buildElement({
      tagName: 'section',
      className: 'helper-banner',
      attributes: { role: 'alert' },
      children: [
        buildElement({ tagName: 'strong', text: 'Slo helper stopped' }),
        this.detailElement,
        this.reconnectButton
      ]
    })
    this.element.hidden = true
  }

  showOffline(): void {
    this.show({ detail: null, reconnecting: false })
  }

  showReconnecting(): void {
    this.show({ detail: null, reconnecting: true })
  }

  showReconnectFailure({ message }: { readonly message: string }): void {
    this.show({ detail: `Reconnect failed: ${message}`, reconnecting: false })
  }

  hide(): void {
    this.element.hidden = true
  }

  private show({ detail, reconnecting }: { readonly detail: string | null; readonly reconnecting: boolean }): void {
    this.element.hidden = false
    this.detailElement.textContent = detail ?? ''
    this.reconnectButton.disabled = reconnecting
    this.reconnectButton.textContent = reconnecting ? 'Reconnecting…' : 'Reconnect'
  }
}
