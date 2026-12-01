import type { ProviderAuthentication, SignInMethod } from '../../../shared/contract'
import { buildElement } from '../dom/buildElement'
import '../styles/auth.css'
import type { ProviderSignInFlow, ProviderSignInView } from './providerSignInFlow'

/**
 * The provider dialog (113.a.2.8 §3, §4, §9.8): a modal over the window with the Providers list and each
 * sign-in step. It renders `ProviderSignInView` and reports the user's choices to `ProviderSignInFlow`.
 * It never calls the bridge.
 *
 * Every render builds the step again. Text the user typed but has not sent is carried into the rebuilt
 * field only while the step stays the same (an update such as the callback notice must not wipe a pasted
 * code). It lives in the field alone, never in the flow's view, and is dropped when the step changes or
 * the field is locked (113.a.2.8 §4.2, §9.8).
 */

export interface ProviderAuthenticationDialogOptions {
  readonly flow: ProviderSignInFlow
}

const PROVIDERS_TITLE: string = 'Providers'
const LOADING_PROVIDERS_TEXT: string = 'Loading providers…'
const PROVIDERS_LEDE_TEXT: string = 'Models from a provider appear in the model menu once it is signed in.'
const METHOD_LABELS: Readonly<Record<SignInMethod, string>> = {
  browser_authorization: 'Browser authorization',
  device_authorization: 'Device authorization',
  api_key: 'Paste an API key'
}
const API_KEY_INSTRUCTIONS: string = 'Slo saves this key as typed. The provider does not check it.'
const OPENROUTER_API_KEY_INSTRUCTIONS: string = 'Slo checks this key with OpenRouter before it saves it.'
const BROWSER_INSTRUCTIONS: string =
  'Sign in on the page that opened in your browser. If the browser cannot reach Slo, paste the code or the final redirect URL below.'
const CALLBACK_UNAVAILABLE_TEXT: string =
  'Slo did not receive the browser callback. Paste the code or the final redirect URL to finish.'
const DEVICE_INSTRUCTIONS: string = 'Open the page on any device and enter the code below. Slo finishes sign-in when the provider approves it.'
const API_KEY_LABEL: string = 'API key'
const RESPONSE_LABEL: string = 'Code or redirect URL'
const SECRET_FIELD_SELECTOR: string = 'input[data-field]'
const FOCUSABLE_SELECTOR: string = 'button:not([disabled]), input:not([disabled])'

/** Text typed into a step's secret field but not sent yet, and whether the field had focus. */
interface UnsentSecretText {
  readonly text: string
  readonly hadFocus: boolean
}

export class ProviderAuthenticationDialog {
  readonly element: HTMLElement
  private readonly flow: ProviderSignInFlow
  private readonly idPrefix: string
  private readonly titleElement: HTMLElement
  private readonly bodyElement: HTMLElement
  /** The step last rendered. Focus moves to the first control only when the step changes, never on a refresh. */
  private renderedStepKey: string | null = null

  constructor({ flow }: ProviderAuthenticationDialogOptions) {
    this.flow = flow
    this.idPrefix = `provider-auth-${crypto.randomUUID()}`
    const titleId: string = `${this.idPrefix}-title`
    // The title names the dialog even while it is hidden, so it starts as the providers title.
    this.titleElement = buildElement({ tagName: 'h2', className: 'auth-dialog__title', text: PROVIDERS_TITLE, attributes: { id: titleId } })
    this.bodyElement = buildElement({ tagName: 'div', className: 'auth-dialog__body' })
    this.element = buildElement({
      tagName: 'div',
      className: 'auth-overlay',
      attributes: { role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': titleId, hidden: '' },
      children: [buildElement({ tagName: 'section', className: 'auth-dialog', children: [this.titleElement, this.bodyElement] })]
    })
    this.element.addEventListener('keydown', (event: KeyboardEvent): void => {
      if (event.key === 'Escape') void this.flow.close()
      if (event.key === 'Tab') this.keepFocusInside({ event })
    })
  }

  /** The dialog is modal: Tab from its last control goes to its first, and Shift+Tab from the first to the last. */
  private keepFocusInside({ event }: { readonly event: KeyboardEvent }): void {
    const controls: HTMLElement[] = [...this.element.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR)]
    const edge: HTMLElement | undefined = event.shiftKey ? controls[0] : controls[controls.length - 1]
    const wrapTo: HTMLElement | undefined = event.shiftKey ? controls[controls.length - 1] : controls[0]
    if (edge === undefined || wrapTo === undefined || document.activeElement !== edge) return
    event.preventDefault()
    wrapTo.focus()
  }

  /** Shows the view's step, or hides the dialog and drops everything it showed when the view is closed. */
  render(view: ProviderSignInView): void {
    if (view.kind === 'closed') {
      this.element.hidden = true
      this.bodyElement.replaceChildren()
      this.renderedStepKey = null
      return
    }
    this.element.hidden = false
    this.titleElement.textContent = titleOf({ view })
    const unsentText: UnsentSecretText | null = stepKeyOf({ view }) === this.renderedStepKey ? this.unsentSecretText() : null
    this.bodyElement.replaceChildren(...this.buildStep({ view }))
    if (unsentText !== null) this.restoreUnsentSecretText({ unsentText })
    this.focusWhenStepChanged({ view })
  }

  private unsentSecretText(): UnsentSecretText | null {
    const input: HTMLInputElement | null = this.bodyElement.querySelector<HTMLInputElement>(SECRET_FIELD_SELECTOR)
    if (input === null) return null
    return { text: input.value, hadFocus: document.activeElement === input }
  }

  /** A locked field (response already sent, or the attempt failed) takes no text back. */
  private restoreUnsentSecretText({ unsentText }: { readonly unsentText: UnsentSecretText }): void {
    const input: HTMLInputElement | null = this.bodyElement.querySelector<HTMLInputElement>(SECRET_FIELD_SELECTOR)
    if (input === null || input.disabled) return
    input.value = unsentText.text
    if (unsentText.hadFocus) input.focus()
  }

  private focusWhenStepChanged({ view }: { readonly view: ProviderSignInView }): void {
    const stepKey: string = stepKeyOf({ view })
    if (stepKey === this.renderedStepKey) return
    this.renderedStepKey = stepKey
    this.bodyElement.querySelector<HTMLElement>(FOCUSABLE_SELECTOR)?.focus()
  }

  private buildStep({ view }: { readonly view: ProviderSignInView }): Node[] {
    switch (view.kind) {
      case 'closed':
        return []
      case 'providers':
        return this.buildProvidersStep({ providers: view.providers, errorMessage: view.errorMessage })
      case 'methods':
        return this.buildMethodsStep({ provider: view.provider })
      case 'api-key':
        return this.buildApiKeyStep({ provider: view.provider, busy: view.busy, message: view.message })
      case 'browser':
        return this.buildBrowserStep({ view })
      case 'device':
        return this.buildDeviceStep({ view })
      case 'succeeded':
        return this.buildSucceededStep({ subject: view.subject, message: view.message })
    }
  }

  private buildProvidersStep({
    providers,
    errorMessage
  }: {
    readonly providers: readonly ProviderAuthentication[] | null
    readonly errorMessage: string | null
  }): Node[] {
    const nodes: Node[] = [paragraph({ text: PROVIDERS_LEDE_TEXT, className: 'auth-dialog__muted' })]
    if (errorMessage !== null) nodes.push(messageParagraph({ text: errorMessage, isError: true }))
    if (providers !== null) {
      nodes.push(
        buildElement({
          tagName: 'ul',
          className: 'auth-providers',
          children: providers.map((provider: ProviderAuthentication): HTMLElement => this.buildProviderRow({ provider }))
        })
      )
    } else if (errorMessage === null) {
      nodes.push(paragraph({ text: LOADING_PROVIDERS_TEXT, className: 'auth-dialog__muted' }))
    }
    nodes.push(this.actionRow({ buttons: [this.closeButton()] }))
    return nodes
  }

  private buildProviderRow({ provider }: { readonly provider: ProviderAuthentication }): HTMLElement {
    const textChildren: HTMLElement[] = [
      buildElement({ tagName: 'p', className: 'auth-provider__name', text: provider.displayName }),
      buildElement({ tagName: 'p', className: 'auth-provider__status', text: statusLineOf({ provider }) })
    ]
    if (provider.notice !== null) {
      textChildren.push(buildElement({ tagName: 'p', className: 'auth-provider__notice', text: provider.notice }))
    }
    return buildElement({
      tagName: 'li',
      className: 'auth-provider',
      attributes: { 'data-provider': provider.provider },
      children: [
        buildElement({ tagName: 'div', className: 'auth-provider__text', children: textChildren }),
        this.button({
          label: 'Sign in',
          action: 'sign-in',
          isPrimary: true,
          onClick: (): void => this.flow.chooseProvider({ provider: provider.provider })
        })
      ]
    })
  }

  private buildMethodsStep({ provider }: { readonly provider: ProviderAuthentication }): Node[] {
    const methodButtons: HTMLButtonElement[] = provider.methods.map((method: SignInMethod): HTMLButtonElement =>
      this.button({
        label: METHOD_LABELS[method],
        action: 'choose-method',
        attributes: { 'data-method': method },
        onClick: (): void => void this.flow.chooseMethod({ method })
      })
    )
    return [
      paragraph({ text: `Choose how to sign in to ${provider.displayName}.` }),
      buildElement({ tagName: 'div', className: 'auth-dialog__choices', children: methodButtons }),
      this.actionRow({ buttons: [this.backButton(), this.closeButton()] })
    ]
  }

  private buildApiKeyStep({
    provider,
    busy,
    message
  }: {
    readonly provider: ProviderAuthentication
    readonly busy: boolean
    readonly message: string | null
  }): Node[] {
    const instructions: string = provider.provider === 'openrouter' ? OPENROUTER_API_KEY_INSTRUCTIONS : API_KEY_INSTRUCTIONS
    const field: SecretField = this.buildSecretField({ field: 'api-key', labelText: API_KEY_LABEL, disabled: busy })
    field.form.addEventListener('submit', (event: Event): void => {
      event.preventDefault()
      const apiKey: string = field.input.value
      field.input.value = ''
      void this.flow.submitApiKey({ apiKey })
    })
    const saveButton: HTMLButtonElement = this.button({ label: 'Save key', action: 'save-key', type: 'submit', isPrimary: true, disabled: busy })
    field.form.append(
      field.row,
      ...(message === null ? [] : [messageParagraph({ text: message, isError: !busy })]),
      this.actionRow({ buttons: [saveButton, this.backButton(), this.closeButton()] })
    )
    return [paragraph({ text: instructions }), field.form]
  }

  private buildBrowserStep({ view }: { readonly view: Extract<ProviderSignInView, { readonly kind: 'browser' }> }): Node[] {
    const isLocked: boolean = view.responseSubmitted || view.failed
    const field: SecretField = this.buildSecretField({ field: 'authorization-response', labelText: RESPONSE_LABEL, disabled: isLocked })
    field.form.addEventListener('submit', (event: Event): void => {
      event.preventDefault()
      const authorizationResponse: string = field.input.value
      field.input.value = ''
      void this.flow.submitAuthorizationResponse({ authorizationResponse })
    })
    const submitButton: HTMLButtonElement = this.button({
      label: 'Submit response',
      action: 'submit-response',
      type: 'submit',
      isPrimary: true,
      disabled: isLocked
    })
    field.form.append(field.row, this.actionRow({ buttons: [submitButton] }))
    const nodes: Node[] = [paragraph({ text: BROWSER_INSTRUCTIONS })]
    if (view.redirectUri !== null) nodes.push(paragraph({ text: `Redirect URI: ${view.redirectUri}`, className: 'auth-dialog__muted' }))
    if (view.callbackUnavailable) nodes.push(paragraph({ text: CALLBACK_UNAVAILABLE_TEXT, className: 'auth-dialog__notice' }))
    if (view.message !== null) nodes.push(messageParagraph({ text: view.message, isError: view.failed }))
    nodes.push(
      this.actionRow({
        buttons: [
          this.button({ label: 'Open again', action: 'open-page', disabled: !view.hasAuthorizationPage, onClick: (): void => void this.flow.openAuthorizationPage() }),
          this.button({ label: 'Copy link', action: 'copy-link', disabled: !view.hasAuthorizationPage, onClick: (): void => void this.flow.copyAuthorizationLink() })
        ]
      }),
      field.form,
      this.actionRow({ buttons: this.attemptButtons({ failed: view.failed }) })
    )
    return nodes
  }

  private buildDeviceStep({ view }: { readonly view: Extract<ProviderSignInView, { readonly kind: 'device' }> }): Node[] {
    const nodes: Node[] = [paragraph({ text: DEVICE_INSTRUCTIONS })]
    if (view.userCode !== null) nodes.push(buildElement({ tagName: 'p', className: 'auth-code', children: [buildElement({ tagName: 'code', text: view.userCode })] }))
    if (view.verificationUri !== null) nodes.push(paragraph({ text: `Page: ${view.verificationUri}`, className: 'auth-dialog__muted' }))
    if (view.expiresInSeconds !== null) nodes.push(paragraph({ text: expiryText({ expiresInSeconds: view.expiresInSeconds }), className: 'auth-dialog__muted' }))
    if (view.message !== null) nodes.push(messageParagraph({ text: view.message, isError: view.failed }))
    nodes.push(
      this.actionRow({
        buttons: [
          this.button({
            label: 'Open page',
            action: 'open-page',
            disabled: view.verificationUri === null,
            onClick: (): void => void this.flow.openAuthorizationPage()
          }),
          this.button({ label: 'Copy code', action: 'copy-code', disabled: view.userCode === null, onClick: (): void => void this.flow.copyUserCode() })
        ]
      }),
      this.actionRow({ buttons: this.attemptButtons({ failed: view.failed }) })
    )
    return nodes
  }

  private buildSucceededStep({ subject, message }: { readonly subject: string | null; readonly message: string }): Node[] {
    const nodes: Node[] = [messageParagraph({ text: message, isError: false })]
    if (subject !== null) nodes.push(paragraph({ text: `Signed in as ${subject}`, className: 'auth-dialog__muted' }))
    nodes.push(
      this.actionRow({
        buttons: [
          this.button({ label: 'Done', action: 'done', isPrimary: true, onClick: (): void => void this.flow.back() }),
          this.closeButton()
        ]
      })
    )
    return nodes
  }

  /** Try again (after a failure), Back and Close. Try again starts a new attempt with the same method. */
  private attemptButtons({ failed }: { readonly failed: boolean }): HTMLButtonElement[] {
    const retry: HTMLButtonElement[] = failed
      ? [this.button({ label: 'Try again', action: 'retry', onClick: (): void => void this.flow.retry() })]
      : []
    return [...retry, this.backButton(), this.closeButton()]
  }

  private buildSecretField({
    field,
    labelText,
    disabled
  }: {
    readonly field: 'api-key' | 'authorization-response'
    readonly labelText: string
    readonly disabled: boolean
  }): SecretField {
    const inputId: string = `${this.idPrefix}-${field}`
    const input: HTMLInputElement = buildElement({
      tagName: 'input',
      className: 'auth-field__input',
      attributes: {
        id: inputId,
        type: 'password',
        'data-field': field,
        autocomplete: 'off',
        spellcheck: 'false'
      }
    })
    input.disabled = disabled
    const row: HTMLElement = buildElement({
      tagName: 'div',
      className: 'auth-field',
      children: [buildElement({ tagName: 'label', className: 'auth-field__label', attributes: { for: inputId }, text: labelText }), input]
    })
    const form: HTMLFormElement = buildElement({ tagName: 'form', className: 'auth-form', attributes: { novalidate: '' } })
    return { form, row, input }
  }

  private actionRow({ buttons }: { readonly buttons: readonly HTMLButtonElement[] }): HTMLElement {
    return buildElement({ tagName: 'div', className: 'auth-dialog__actions', children: buttons })
  }

  private backButton(): HTMLButtonElement {
    return this.button({ label: 'Back', action: 'back', onClick: (): void => void this.flow.back() })
  }

  private closeButton(): HTMLButtonElement {
    return this.button({ label: 'Close', action: 'close', onClick: (): void => void this.flow.close() })
  }

  /** `isPrimary` marks the one action a step moves forward with; every other button is plain. */
  private button({
    label,
    action,
    type = 'button',
    isPrimary = false,
    disabled = false,
    attributes = {},
    onClick
  }: {
    readonly label: string
    readonly action: string
    readonly type?: 'button' | 'submit'
    readonly isPrimary?: boolean
    readonly disabled?: boolean
    readonly attributes?: Readonly<Record<string, string>>
    readonly onClick?: () => void
  }): HTMLButtonElement {
    const button: HTMLButtonElement = buildElement({
      tagName: 'button',
      className: isPrimary ? 'btn btn--primary' : 'btn',
      text: label,
      attributes: { type, 'data-action': action, ...attributes }
    })
    button.disabled = disabled
    if (onClick !== undefined) button.addEventListener('click', onClick)
    return button
  }
}

/** A password field, its label row and the form it submits, as one unit the step can append. */
interface SecretField {
  readonly form: HTMLFormElement
  readonly row: HTMLElement
  readonly input: HTMLInputElement
}

function titleOf({ view }: { readonly view: ProviderSignInView }): string {
  if (view.kind === 'closed' || view.kind === 'providers') return PROVIDERS_TITLE
  return `Sign in to ${view.provider.displayName}`
}

/** Names the step, so a refresh of the same step keeps focus where the user put it. */
function stepKeyOf({ view }: { readonly view: ProviderSignInView }): string {
  switch (view.kind) {
    case 'closed':
      return 'closed'
    case 'providers':
      return view.providers === null ? 'providers:loading' : 'providers:listed'
    case 'methods':
    case 'api-key':
      return `${view.kind}:${view.provider.provider}`
    case 'browser':
    case 'device':
      return `${view.kind}:${view.attemptId}`
    case 'succeeded':
      return `succeeded:${view.provider.provider}`
  }
}

/** The one status line of a provider row (113.a.2.8 §4.1). */
function statusLineOf({ provider }: { readonly provider: ProviderAuthentication }): string {
  switch (provider.state) {
    case 'expired':
      return 'Sign-in expired. Sign in again.'
    case 'signed_out':
      return 'Not signed in'
    case 'signed_in':
      return signedInLineOf({ provider })
  }
}

function signedInLineOf({ provider }: { readonly provider: ProviderAuthentication }): string {
  switch (provider.source) {
    case 'environment':
      return 'Signed in from an environment variable. A saved credential is used only when it is unset.'
    case 'legacy':
      return 'Signed in from Claude Code credentials'
    case 'store':
      if (provider.authType === 'api_key') return 'Signed in with an API key'
      return provider.subject === null ? 'Signed in' : `Signed in as ${provider.subject}`
    case null:
      return 'Signed in'
  }
}

/** The page shows the code until it expires, rounded up to whole minutes (113.a.2.8 §4.5). */
function expiryText({ expiresInSeconds }: { readonly expiresInSeconds: number }): string {
  const minutes: number = Math.ceil(expiresInSeconds / 60)
  return `Code expires in ${minutes} ${minutes === 1 ? 'minute' : 'minutes'}`
}

function paragraph({ text, className }: { readonly text: string; readonly className?: string }): HTMLElement {
  return buildElement({ tagName: 'p', className: className ?? 'auth-dialog__text', text })
}

/** A message line. Errors are alerts; progress and results are status updates. */
function messageParagraph({ text, isError }: { readonly text: string; readonly isError: boolean }): HTMLElement {
  return buildElement({
    tagName: 'p',
    className: 'auth-dialog__message',
    text,
    attributes: { role: isError ? 'alert' : 'status' }
  })
}
