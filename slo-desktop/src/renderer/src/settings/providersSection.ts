import { buildElement } from '../dom/buildElement'
import type { SettingsNode, SettingsSection } from './settingsSection'

/** What the Providers section asks of the provider dialog's owner (`DesktopApp`). */
export interface ProvidersSectionOptions {
  /** Opens the one provider dialog (113.a.2.8 A1), the same one `/auth` opens. Never rejects. */
  readonly openProviders: () => Promise<void>
}

/**
 * The Providers section of the Settings page (114.b.S): the way to the provider dialog of 113.a.2.8, which the
 * sidebar footer used to open. It owns no sign-in state: `DesktopApp` owns the one `ProviderSignInFlow` and its
 * dialog, which opens over the page.
 */
export class ProvidersSection implements SettingsSection {
  readonly element: HTMLElement

  constructor({ openProviders }: ProvidersSectionOptions) {
    const openButton: HTMLButtonElement = buildElement({
      tagName: 'button',
      className: 'btn btn--primary',
      text: 'Manage providers',
      attributes: { type: 'button', 'data-providers-action': 'open' }
    })
    openButton.addEventListener('click', (): void => void openProviders())
    this.element = buildElement({
      tagName: 'section',
      className: 'settings-panel',
      attributes: { 'aria-label': 'Providers' },
      children: [
        buildElement({ tagName: 'h2', className: 'settings-heading', text: 'Providers' }),
        buildElement({
          tagName: 'p',
          className: 'settings-intro',
          text: 'Sign in to a provider, or paste its API key, so its models appear in the model menu.'
        }),
        openButton
      ]
    })
  }

  /** Providers belong to this computer, not to the chosen node, so there is nothing to load. */
  async showNode(_options: { readonly node: SettingsNode }): Promise<void> {
    return undefined
  }
}
