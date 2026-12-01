import type { ProviderAuthentication, ProviderId, ProviderSignInUpdate, SignInMethod, SloDesktopBridge } from '../../../shared/contract'
import { bridgeErrorCodeOf, describeError } from '../app/bridgeErrors'

/**
 * What the provider dialog shows (113.a.2.8 §9.8). Each view is plain data: the flow never puts a secret
 * (API key, pasted response), the browser authorize URL or a token in one.
 */
export type ProviderSignInView =
  | { readonly kind: 'closed' }
  | { readonly kind: 'providers'; readonly providers: readonly ProviderAuthentication[] | null; readonly errorMessage: string | null }
  | { readonly kind: 'methods'; readonly provider: ProviderAuthentication }
  | { readonly kind: 'api-key'; readonly provider: ProviderAuthentication; readonly busy: boolean; readonly message: string | null }
  | {
      readonly kind: 'browser'
      readonly provider: ProviderAuthentication
      readonly attemptId: string
      readonly redirectUri: string | null
      readonly hasAuthorizationPage: boolean
      readonly callbackUnavailable: boolean
      readonly responseSubmitted: boolean
      readonly failed: boolean
      readonly message: string | null
    }
  | {
      readonly kind: 'device'
      readonly provider: ProviderAuthentication
      readonly attemptId: string
      readonly userCode: string | null
      readonly verificationUri: string | null
      readonly expiresInSeconds: number | null
      readonly failed: boolean
      readonly message: string | null
    }
  | { readonly kind: 'succeeded'; readonly provider: ProviderAuthentication; readonly subject: string | null; readonly message: string }

export interface ProviderSignInFlowOptions {
  readonly bridge: SloDesktopBridge
  readonly onChange: (view: ProviderSignInView) => void
  /** Defaults to `crypto.randomUUID`. */
  readonly createAttemptId?: () => string
}

/** A method whose attempt finishes on a page: the browser authorize page, or a device code the user enters elsewhere. */
type PageMethod = Extract<SignInMethod, 'browser_authorization' | 'device_authorization'>

const PREPARING_TEXT: string = 'Preparing sign-in instructions…'
const WAITING_TEXT: string = 'Waiting for approval…'
const SUBMITTED_TEXT: string = 'Response submitted; waiting for the provider…'
const API_KEY_REQUIRED_TEXT: string = 'API key is required.'
const SIGNED_IN_TEXT: string = 'Signed in.'
const FAILED_FALLBACK_TEXT: string = 'Sign-in failed. Use Back to retry.'
/** The helper predates the sign-in operations, so the desktop cannot sign in with it. */
const UPDATE_SLO_TEXT: string = 'This Slo version cannot sign in from the desktop. Update Slo.'

/**
 * The state machine of the provider dialog (113.a.2.8 §9.8). It is the only caller of the sign-in bridge
 * methods, and the dialog only renders `view()` and calls these methods.
 *
 * At most one attempt is active. Its id is generated here; updates for any other id are ignored. Every
 * method that ends an attempt (Back, Close, Retry, a finished attempt) tells main to cancel it.
 */
export class ProviderSignInFlow {
  private readonly bridge: SloDesktopBridge
  private readonly onChange: ProviderSignInFlowOptions['onChange']
  private readonly createAttemptId: () => string
  private current: ProviderSignInView = { kind: 'closed' }
  /**
   * The attempt the helper runs for this dialog, or null. A failed submit keeps it, because the helper
   * may still hold the attempt; cancelling a finished attempt is a no-op.
   */
  private activeAttemptId: string | null = null

  constructor({ bridge, onChange, createAttemptId = (): string => crypto.randomUUID() }: ProviderSignInFlowOptions) {
    this.bridge = bridge
    this.onChange = onChange
    this.createAttemptId = createAttemptId
  }

  view(): ProviderSignInView {
    return this.current
  }

  /** Opens the dialog on the provider list. An attempt still running from an earlier open is cancelled first. */
  async open(): Promise<void> {
    this.publish(providersLoadingView())
    await this.cancelActiveAttempt()
    await this.loadProviders()
  }

  /** Moves from the provider list to the provider's methods, or straight to its API-key step when it has no other method. */
  chooseProvider({ provider }: { readonly provider: ProviderId }): void {
    const view: ProviderSignInView = this.current
    if (view.kind !== 'providers' || view.providers === null) return
    const chosen: ProviderAuthentication | undefined = view.providers.find((candidate: ProviderAuthentication): boolean => candidate.provider === provider)
    if (chosen === undefined) return
    this.publish(isApiKeyOnly({ provider: chosen }) ? apiKeyView({ provider: chosen }) : { kind: 'methods', provider: chosen })
  }

  async chooseMethod({ method }: { readonly method: SignInMethod }): Promise<void> {
    const view: ProviderSignInView = this.current
    if (view.kind !== 'methods') return
    if (method === 'api_key') {
      this.publish(apiKeyView({ provider: view.provider }))
      return
    }
    await this.startPageSignIn({ provider: view.provider, method })
  }

  /** Sends the key once. The key is passed to the helper and kept nowhere in the flow. */
  async submitApiKey({ apiKey }: { readonly apiKey: string }): Promise<void> {
    const view: ProviderSignInView = this.current
    if (view.kind !== 'api-key' || view.busy) return
    if (apiKey.trim() === '') {
      this.publish({ ...view, message: API_KEY_REQUIRED_TEXT })
      return
    }
    const attemptId: string = this.createAttemptId()
    this.activeAttemptId = attemptId
    this.publish({ ...view, busy: true, message: null })
    try {
      await this.bridge.startProviderSignIn({ attemptId, provider: view.provider.provider, method: 'api_key', apiKey })
    } catch (error: unknown) {
      if (this.activeAttemptId !== attemptId) return
      this.activeAttemptId = null
      this.failApiKeyStep({ error })
    }
  }

  /**
   * Sends the pasted response once. A second response for the same attempt is not sent, and a
   * blank one is ignored. A refused response ends the attempt's page step as failed.
   */
  async submitAuthorizationResponse({ authorizationResponse }: { readonly authorizationResponse: string }): Promise<void> {
    const view: ProviderSignInView = this.current
    if (view.kind !== 'browser' || view.responseSubmitted || view.failed) return
    if (authorizationResponse.trim() === '') return
    const attemptId: string = view.attemptId
    this.publish({ ...view, responseSubmitted: true, message: SUBMITTED_TEXT })
    try {
      await this.bridge.submitAuthorizationResponse({ attemptId, authorizationResponse })
    } catch (error: unknown) {
      if (this.activeAttemptId !== attemptId) return
      this.failPageStep({ error })
    }
  }

  async openAuthorizationPage(): Promise<void> {
    const attemptId: string | null = this.activeAttemptId
    if (attemptId === null) return
    try {
      await this.bridge.openAuthorizationPage({ attemptId })
    } catch (error: unknown) {
      this.showPageMessage({ error })
    }
  }

  async copyAuthorizationLink(): Promise<void> {
    const attemptId: string | null = this.activeAttemptId
    if (attemptId === null) return
    try {
      await this.bridge.copyAuthorizationLink({ attemptId })
    } catch (error: unknown) {
      this.showPageMessage({ error })
    }
  }

  async copyUserCode(): Promise<void> {
    const view: ProviderSignInView = this.current
    if (view.kind !== 'device' || view.userCode === null) return
    try {
      await this.bridge.copyText({ text: view.userCode })
    } catch (error: unknown) {
      this.showPageMessage({ error })
    }
  }

  /** Starts a new attempt with the same page method after a failed one. */
  async retry(): Promise<void> {
    const view: ProviderSignInView = this.current
    if ((view.kind !== 'browser' && view.kind !== 'device') || !view.failed) return
    await this.cancelActiveAttempt()
    const method: PageMethod = view.kind === 'browser' ? 'browser_authorization' : 'device_authorization'
    await this.startPageSignIn({ provider: view.provider, method })
  }

  /**
   * Cancels the running attempt, then returns to the previous step. The providers step is read again,
   * so a sign-in that just finished shows the new status. A provider with only an API key has no methods step.
   */
  async back(): Promise<void> {
    const view: ProviderSignInView = this.current
    await this.cancelActiveAttempt()
    if (view.kind === 'methods' || view.kind === 'succeeded' || (view.kind === 'api-key' && isApiKeyOnly({ provider: view.provider }))) {
      await this.showProviders()
      return
    }
    if (view.kind === 'api-key' || view.kind === 'browser' || view.kind === 'device') {
      this.publish({ kind: 'methods', provider: view.provider })
    }
  }

  /** Cancels the running attempt, if any, and closes the dialog. */
  async close(): Promise<void> {
    await this.cancelActiveAttempt()
    this.publish({ kind: 'closed' })
  }

  /**
   * Applies one update from main. Updates for another attempt, or for an attempt this flow no longer
   * holds (cancelled, or already finished), are dropped.
   */
  receiveUpdate(update: ProviderSignInUpdate): void {
    if (this.activeAttemptId !== update.attemptId) return
    switch (update.stage) {
      case 'browser_authorization':
        this.showBrowserAuthorization({ update })
        return
      case 'device_authorization':
        this.showDeviceCode({ update })
        return
      case 'callback_unavailable':
        this.showCallbackUnavailable()
        return
      case 'verifying':
        this.showVerifying({ update })
        return
      case 'succeeded':
        this.finishSucceeded({ update })
        return
      case 'failed':
        this.finishFailed({ update })
        return
    }
  }

  private publish(view: ProviderSignInView): void {
    this.current = view
    this.onChange(view)
  }

  /** Reads the provider rows. Only a dialog still on the list applies the answer. */
  private async loadProviders(): Promise<void> {
    try {
      const providers: ProviderAuthentication[] = await this.bridge.listProviderAuthentications()
      if (this.current.kind !== 'providers') return
      this.publish({ kind: 'providers', providers, errorMessage: null })
    } catch (error: unknown) {
      if (this.current.kind !== 'providers') return
      this.publish({ kind: 'providers', providers: null, errorMessage: describeSignInError({ error }) })
    }
  }

  private async showProviders(): Promise<void> {
    this.publish(providersLoadingView())
    await this.loadProviders()
  }

  /**
   * Starts a browser or device attempt. The page or code arrives later as updates, so the step shows the
   * preparing text until then. A refused start ends the attempt, because the helper never began it.
   */
  private async startPageSignIn({ provider, method }: { readonly provider: ProviderAuthentication; readonly method: PageMethod }): Promise<void> {
    const attemptId: string = this.createAttemptId()
    this.activeAttemptId = attemptId
    this.publish(pageStepView({ provider, method, attemptId }))
    try {
      await this.bridge.startProviderSignIn({ attemptId, provider: provider.provider, method })
    } catch (error: unknown) {
      if (this.activeAttemptId !== attemptId) return
      this.activeAttemptId = null
      this.failPageStep({ error })
    }
  }

  /** Forgets the attempt at once, then asks main to cancel it. A failed cancel means the helper is gone, which main already reports. */
  private async cancelActiveAttempt(): Promise<void> {
    const attemptId: string | null = this.activeAttemptId
    if (attemptId === null) return
    this.activeAttemptId = null
    try {
      await this.bridge.cancelProviderSignIn({ attemptId })
    } catch {
      // The attempt is forgotten either way; nothing for the user to act on.
    }
  }

  private showBrowserAuthorization({ update }: { readonly update: ProviderSignInUpdate }): void {
    const view: ProviderSignInView = this.current
    if (view.kind !== 'browser') return
    this.publish({ ...view, hasAuthorizationPage: update.hasAuthorizationPage, redirectUri: update.redirectUri, message: WAITING_TEXT })
  }

  private showDeviceCode({ update }: { readonly update: ProviderSignInUpdate }): void {
    const view: ProviderSignInView = this.current
    if (view.kind !== 'device') return
    this.publish({
      ...view,
      userCode: update.userCode,
      verificationUri: update.verificationUri,
      expiresInSeconds: update.expiresInSeconds,
      message: WAITING_TEXT
    })
  }

  private showCallbackUnavailable(): void {
    const view: ProviderSignInView = this.current
    if (view.kind !== 'browser') return
    this.publish({ ...view, callbackUnavailable: true })
  }

  private showVerifying({ update }: { readonly update: ProviderSignInUpdate }): void {
    const view: ProviderSignInView = this.current
    if (view.kind !== 'api-key') return
    this.publish({ ...view, busy: true, message: update.message })
  }

  private finishSucceeded({ update }: { readonly update: ProviderSignInUpdate }): void {
    const provider: ProviderAuthentication | null = providerOf({ view: this.current })
    this.activeAttemptId = null
    if (provider === null) return
    this.publish({ kind: 'succeeded', provider, subject: update.subject, message: update.message ?? SIGNED_IN_TEXT })
  }

  private finishFailed({ update }: { readonly update: ProviderSignInUpdate }): void {
    this.activeAttemptId = null
    const message: string = update.message ?? FAILED_FALLBACK_TEXT
    const view: ProviderSignInView = this.current
    if (view.kind === 'api-key') {
      this.publish({ ...view, busy: false, message })
      return
    }
    if (view.kind === 'browser' || view.kind === 'device') this.publish({ ...view, failed: true, message })
  }

  private failApiKeyStep({ error }: { readonly error: unknown }): void {
    const view: ProviderSignInView = this.current
    if (view.kind !== 'api-key') return
    this.publish({ ...view, busy: false, message: describeSignInError({ error }) })
  }

  private failPageStep({ error }: { readonly error: unknown }): void {
    const view: ProviderSignInView = this.current
    if (view.kind !== 'browser' && view.kind !== 'device') return
    this.publish({ ...view, failed: true, message: describeSignInError({ error }) })
  }

  /** A page action that failed keeps the attempt running, so its refusal is only a message. */
  private showPageMessage({ error }: { readonly error: unknown }): void {
    const view: ProviderSignInView = this.current
    if (view.kind !== 'browser' && view.kind !== 'device') return
    this.publish({ ...view, message: describeSignInError({ error }) })
  }
}

function providersLoadingView(): ProviderSignInView {
  return { kind: 'providers', providers: null, errorMessage: null }
}

function apiKeyView({ provider }: { readonly provider: ProviderAuthentication }): ProviderSignInView {
  return { kind: 'api-key', provider, busy: false, message: null }
}

function pageStepView({
  provider,
  method,
  attemptId
}: {
  readonly provider: ProviderAuthentication
  readonly method: PageMethod
  readonly attemptId: string
}): ProviderSignInView {
  if (method === 'browser_authorization') {
    return {
      kind: 'browser',
      provider,
      attemptId,
      redirectUri: null,
      hasAuthorizationPage: false,
      callbackUnavailable: false,
      responseSubmitted: false,
      failed: false,
      message: PREPARING_TEXT
    }
  }
  return {
    kind: 'device',
    provider,
    attemptId,
    userCode: null,
    verificationUri: null,
    expiresInSeconds: null,
    failed: false,
    message: PREPARING_TEXT
  }
}

/** True when the helper offers the provider only an API key, so the dialog goes straight to that step. */
function isApiKeyOnly({ provider }: { readonly provider: ProviderAuthentication }): boolean {
  return provider.methods.every((method: SignInMethod): boolean => method === 'api_key')
}

/** The provider a view is about, or null for the views that have none. */
function providerOf({ view }: { readonly view: ProviderSignInView }): ProviderAuthentication | null {
  switch (view.kind) {
    case 'closed':
    case 'providers':
      return null
    case 'methods':
    case 'api-key':
    case 'browser':
    case 'device':
    case 'succeeded':
      return view.provider
  }
}

/** The text for a refusal. The helper's "unknown operation" means it predates sign-in, so the copy says to update Slo. */
function describeSignInError({ error }: { readonly error: unknown }): string {
  return bridgeErrorCodeOf(error) === 'unknown_operation' ? UPDATE_SLO_TEXT : describeError(error)
}
