import type { HelperOperation, HelperResult } from '../helper/helperContract'
import type { HelperRequestInput } from '../helper/sloHelperProcess'
import { isWebPageUrl } from '../externalLinks'
import {
  DesktopBridgeError,
  type ProviderId,
  type ProviderSignInReferenceInput,
  type ProviderSignInUpdate,
  type SignInMethod,
  type SignInStage,
  type StartProviderSignInInput,
  type SubmitAuthorizationResponseInput
} from '../../shared/contract'

const COULD_NOT_OPEN_PAGE_MESSAGE = '[slo-desktop] could not open the sign-in page'
const NO_PAGE_MESSAGE = 'No sign-in page is open for this attempt.'
const HELPER_STOPPED_MESSAGE = 'The Slo helper stopped. Start sign-in again.'
const SIGN_IN_IN_PROGRESS_MESSAGE = 'Another sign-in is in progress. Cancel it first.'
const COULD_NOT_CANCEL_MESSAGE = '[slo-desktop] could not cancel a sign-in attempt'

/** Stages after which the helper sends no further update for the attempt. */
function isFinalStage({ stage }: { readonly stage: SignInStage }): boolean {
  return stage === 'succeeded' || stage === 'failed'
}

/** Inputs for {@link AuthAttemptRegistry}. Every effect outside the registry goes through one of these. */
export interface AuthAttemptRegistryOptions {
  /** Sends one request to the helper. It is the only way the registry reaches the helper. */
  readonly request: <TOperation extends HelperOperation>(
    input: HelperRequestInput<TOperation>
  ) => Promise<HelperResult<TOperation>>
  /** Delivers an update to the window. The update never carries the authorize URL. */
  readonly publishUpdate: (update: ProviderSignInUpdate) => void
  readonly openExternal: (url: string) => Promise<void>
  readonly writeClipboard: (text: string) => void
}

/** The sign-in attempt this window owns, and the authorize page main holds for it. */
interface ActiveAttempt {
  readonly attemptId: string
  readonly provider: ProviderId
  readonly method: SignInMethod
  /** Only a web page link is ever stored (`isWebPageUrl`). Null until the helper sends one. */
  authorizationPageUrl: string | null
  /** True once the first browser authorization update has opened the page. */
  pageOpened: boolean
}

/**
 * Holds the one sign-in attempt a window runs (113.a.2.8 §2.2). The helper answers one attempt at a
 * time, so the registry keeps one attempt too. The authorize URL stays here: the renderer receives
 * only `hasAuthorizationPage`.
 */
export class AuthAttemptRegistry {
  private readonly options: AuthAttemptRegistryOptions
  private active: ActiveAttempt | null = null

  constructor(options: AuthAttemptRegistryOptions) {
    this.options = options
  }

  /**
   * Starts a sign-in in the helper. The attempt is recorded before the request, so an update the helper
   * sends before it answers is not dropped.
   *
   * @param {StartProviderSignInInput} input - The attempt, provider and method; the API key travels once.
   * A start while another attempt is active is refused here and never reaches the helper. Replacing the
   * active attempt would leave the first one running in the helper with nobody to cancel it.
   *
   * A failed start also asks the helper to cancel the attempt. A request that timed out may still be
   * started by the helper later, and that attempt would block every new sign-in until it expires.
   *
   * @returns {Promise<null>} Resolves once the helper has started the attempt.
   * @throws {DesktopBridgeError} `sign_in_in_progress` while another attempt is active, or the helper's
   * refusal. A refused attempt is forgotten.
   */
  async start(input: StartProviderSignInInput): Promise<null> {
    if (this.active !== null) {
      throw new DesktopBridgeError({ code: 'sign_in_in_progress', message: SIGN_IN_IN_PROGRESS_MESSAGE })
    }
    this.active = {
      attemptId: input.attemptId,
      provider: input.provider,
      method: input.method,
      authorizationPageUrl: null,
      pageOpened: false
    }
    try {
      await this.options.request({ operation: 'start_provider_sign_in', payload: input })
    } catch (error: unknown) {
      this.forgetAttempt({ attemptId: input.attemptId })
      void this.cancelInHelper({ attemptId: input.attemptId })
      throw error
    }
    return null
  }

  /** Asks the helper to cancel an attempt this registry no longer holds. A failure is logged: nothing else can be done. */
  private async cancelInHelper({ attemptId }: { readonly attemptId: string }): Promise<void> {
    try {
      await this.options.request({ operation: 'cancel_provider_sign_in', payload: { attemptId } })
    } catch {
      console.error(COULD_NOT_CANCEL_MESSAGE)
    }
  }

  private forgetAttempt({ attemptId }: { readonly attemptId: string }): void {
    if (this.active?.attemptId === attemptId) this.active = null
  }

  /**
   * Forwards the pasted authorization response. The helper refuses a second paste for the same attempt.
   *
   * @param {SubmitAuthorizationResponseInput} input - The attempt and the pasted response. The response is secret.
   * @returns {Promise<null>} Resolves once the helper has queued the response.
   * @throws {DesktopBridgeError} The helper's refusal, such as `sign_in_not_found`.
   */
  async submitResponse(input: SubmitAuthorizationResponseInput): Promise<null> {
    await this.options.request({ operation: 'submit_authorization_response', payload: input })
    return null
  }

  /**
   * Cancels the attempt. The window forgets it first, so an update that arrives during the cancel is dropped.
   * An unknown or finished attempt is a no-op in the helper.
   *
   * @param {ProviderSignInReferenceInput} input - The attempt to cancel.
   * @returns {Promise<null>} Resolves once the helper has cancelled the attempt.
   * @throws {DesktopBridgeError} The helper's failure, when the helper cannot be reached.
   */
  async cancel(input: ProviderSignInReferenceInput): Promise<null> {
    this.forgetAttempt({ attemptId: input.attemptId })
    await this.options.request({ operation: 'cancel_provider_sign_in', payload: input })
    return null
  }

  /**
   * Opens the page this registry holds for the attempt again ("Open again"). A refused open is logged,
   * as the automatic open is.
   *
   * @param {ProviderSignInReferenceInput} input - The attempt whose page to open.
   * @returns {Promise<null>} Resolves once the shell has been asked to open the page.
   * @throws {DesktopBridgeError} `authorization_page_unavailable` when the attempt is not active or holds no page.
   */
  async openAuthorizationPage(input: ProviderSignInReferenceInput): Promise<null> {
    await this.openPage({ url: this.heldPageUrl({ attemptId: input.attemptId }) })
    return null
  }

  /**
   * Copies the held page link to the clipboard.
   *
   * @param {ProviderSignInReferenceInput} input - The attempt whose page link to copy.
   * @returns {null} Null once the link is on the clipboard.
   * @throws {DesktopBridgeError} `authorization_page_unavailable` when the attempt is not active or holds no page.
   */
  copyAuthorizationLink(input: ProviderSignInReferenceInput): null {
    this.options.writeClipboard(this.heldPageUrl({ attemptId: input.attemptId }))
    return null
  }

  private heldPageUrl({ attemptId }: { readonly attemptId: string }): string {
    const url: string | null = this.activeAttemptFor({ attemptId })?.authorizationPageUrl ?? null
    if (url === null) {
      throw new DesktopBridgeError({ code: 'authorization_page_unavailable', message: NO_PAGE_MESSAGE })
    }
    return url
  }

  /**
   * Applies one update the helper sent and publishes it to the window. Updates for any other attempt
   * are dropped. The first browser authorization update opens the page once.
   *
   * The window never receives the authorize URL. `hasAuthorizationPage` tells it whether this registry
   * holds a page after the update. A final update (`succeeded` or `failed`) ends the attempt, so it
   * reports no page.
   *
   * @param {{ update: ProviderSignInUpdate; authorizationPageUrl: string | null }} input - The update, and
   * the page URL the helper sent with it. Null when the update carries none.
   */
  receiveUpdate(input: { readonly update: ProviderSignInUpdate; readonly authorizationPageUrl: string | null }): void {
    const attempt: ActiveAttempt | null = this.activeAttemptFor({ attemptId: input.update.attemptId })
    if (attempt === null) return
    if (isFinalStage({ stage: input.update.stage })) {
      this.active = null
      this.options.publishUpdate({ ...input.update, hasAuthorizationPage: false })
      return
    }
    this.holdPageUrl({ attempt, authorizationPageUrl: input.authorizationPageUrl })
    if (input.update.stage === 'browser_authorization') this.openPageOnce({ attempt })
    this.options.publishUpdate({ ...input.update, hasAuthorizationPage: attempt.authorizationPageUrl !== null })
  }

  private activeAttemptFor({ attemptId }: { readonly attemptId: string }): ActiveAttempt | null {
    const attempt: ActiveAttempt | null = this.active
    return attempt !== null && attempt.attemptId === attemptId ? attempt : null
  }

  /** Keeps the page URL only when it is a web page link. A later update without a URL keeps the held one. */
  private holdPageUrl({
    attempt,
    authorizationPageUrl
  }: {
    readonly attempt: ActiveAttempt
    readonly authorizationPageUrl: string | null
  }): void {
    if (authorizationPageUrl === null || !isWebPageUrl({ url: authorizationPageUrl })) return
    attempt.authorizationPageUrl = authorizationPageUrl
  }

  /** Opens the held page the first time a browser authorization update names one. */
  private openPageOnce({ attempt }: { readonly attempt: ActiveAttempt }): void {
    if (attempt.pageOpened || attempt.authorizationPageUrl === null) return
    attempt.pageOpened = true
    void this.openPage({ url: attempt.authorizationPageUrl })
  }

  /** Hands the page to the shell. A refusal is logged without the URL: the link is a secret-bearing address. */
  private async openPage({ url }: { readonly url: string }): Promise<void> {
    try {
      await this.options.openExternal(url)
    } catch {
      console.error(COULD_NOT_OPEN_PAGE_MESSAGE)
    }
  }

  /**
   * Fails the active attempt because the helper process exited. The helper keeps no attempt after it
   * exits, so the window is told to start again. Does nothing when no attempt is active.
   */
  helperStopped(): void {
    const attempt: ActiveAttempt | null = this.active
    if (attempt === null) return
    this.options.publishUpdate(helperStoppedUpdate({ attempt }))
    this.active = null
  }

  /**
   * Releases the attempt when its window goes away: a reload, a navigation, a crashed renderer or a close.
   * It forgets the attempt and asks the helper to cancel it. A failed cancel is logged, because nothing
   * can be done about it: the helper drops its attempt when it exits.
   */
  async releaseAll(): Promise<void> {
    const attempt: ActiveAttempt | null = this.active
    if (attempt === null) return
    this.active = null
    await this.cancelInHelper({ attemptId: attempt.attemptId })
  }
}

function helperStoppedUpdate({ attempt }: { readonly attempt: ActiveAttempt }): ProviderSignInUpdate {
  return {
    attemptId: attempt.attemptId,
    provider: attempt.provider,
    method: attempt.method,
    stage: 'failed',
    hasAuthorizationPage: false,
    redirectUri: null,
    userCode: null,
    verificationUri: null,
    expiresInSeconds: null,
    subject: null,
    message: HELPER_STOPPED_MESSAGE,
    failureCode: 'helper_unavailable'
  }
}
