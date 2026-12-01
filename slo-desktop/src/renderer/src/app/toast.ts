import { buildElement } from '../dom/buildElement'

const TOAST_VISIBLE_MS: number = 5_000

/**
 * A short message for a failure that has no chat bubble, such as a rejected Stop or a hide that
 * the helper refused. Each new message replaces the last and restarts the timer.
 */
export class Toast {
  readonly element: HTMLElement
  private hideTimerId: number | null = null

  constructor() {
    this.element = buildElement({
      tagName: 'div',
      className: 'toast',
      attributes: { role: 'status', 'aria-live': 'polite' }
    })
  }

  show({ message }: { readonly message: string }): void {
    this.element.textContent = message
    this.element.classList.add('is-on')
    if (this.hideTimerId !== null) window.clearTimeout(this.hideTimerId)
    this.hideTimerId = window.setTimeout((): void => this.hide(), TOAST_VISIBLE_MS)
  }

  private hide(): void {
    this.element.classList.remove('is-on')
    this.hideTimerId = null
  }
}
