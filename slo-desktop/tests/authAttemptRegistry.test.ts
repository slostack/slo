import { afterEach, describe, expect, it, vi } from 'vitest'
import { AuthAttemptRegistry } from '../src/main/auth/authAttemptRegistry'
import type { HelperOperation, HelperResult } from '../src/main/helper/helperContract'
import type { HelperRequestInput } from '../src/main/helper/sloHelperProcess'
import {
  DesktopBridgeError,
  type ProviderId,
  type ProviderSignInUpdate,
  type SignInFailureCode,
  type SignInMethod,
  type SignInStage,
  type StartProviderSignInInput
} from '../src/shared/contract'

/**
 * 113.a.2.8 §9.7: the registry owns the sign-in attempt that a window started. The process and OS
 * boundaries (the helper request, the publish to the window, the shell and the clipboard) are recorded
 * doubles. The registry runs for real. The journey through a real helper is in
 * authAttemptRegistry.helper.test.ts.
 */

const ATTEMPT_ID = '3f2a9c1e-7b4d-4e8a-9c6f-1a2b3c4d5e6f'
const OTHER_ATTEMPT_ID = '3f2a9c1e-7b4d-4e8a-9c6f-1a2b3c4d5e70'
const AUTHORIZE_URL = 'https://auth.example.test/oauth/authorize?client_id=slo&state=one-time-state'
const DEVICE_PAGE_URL = 'https://auth.example.test/device'
const HELPER_STOPPED_MESSAGE = 'The Slo helper stopped. Start sign-in again.'
const NO_PAGE_MESSAGE = 'No sign-in page is open for this attempt.'
const COULD_NOT_OPEN_MESSAGE = '[slo-desktop] could not open the sign-in page'

const BROWSER_START: StartProviderSignInInput = {
  attemptId: ATTEMPT_ID,
  provider: 'anthropic',
  method: 'browser_authorization'
}

interface RecordedRequest {
  readonly operation: HelperOperation
  readonly payload: unknown
}

interface RegistryHarnessOptions {
  /** Answers these operations with the error instead of success. */
  readonly failingOperations?: Partial<Record<HelperOperation, DesktopBridgeError>>
  /** Runs before the helper answers, so a test can deliver an update while a request is in flight. */
  readonly onRequest?: (request: RecordedRequest) => void
  /** Makes the shell refuse every page. The refusal message contains the URL, to prove it is never logged. */
  readonly refuseOpen?: boolean
}

interface RegistryHarness {
  readonly registry: AuthAttemptRegistry
  readonly requests: RecordedRequest[]
  readonly published: ProviderSignInUpdate[]
  readonly openedUrls: string[]
  readonly copiedTexts: string[]
}

interface ReceiveFromHelperOptions {
  readonly registry: AuthAttemptRegistry
  readonly stage: SignInStage
  readonly provider?: ProviderId
  readonly method?: SignInMethod
  readonly attemptId?: string
  /** The page URL the helper sent with the update. Null when the update carries none. */
  readonly authorizationPageUrl?: string | null
  readonly failureCode?: SignInFailureCode | null
}

afterEach(() => {
  vi.restoreAllMocks()
})

function createHarness(options: RegistryHarnessOptions = {}): RegistryHarness {
  const requests: RecordedRequest[] = []
  const published: ProviderSignInUpdate[] = []
  const openedUrls: string[] = []
  const copiedTexts: string[] = []
  const registry: AuthAttemptRegistry = new AuthAttemptRegistry({
    request: async <TOperation extends HelperOperation>(
      input: HelperRequestInput<TOperation>
    ): Promise<HelperResult<TOperation>> => {
      const request: RecordedRequest = { operation: input.operation, payload: input.payload }
      requests.push(request)
      options.onRequest?.(request)
      const failure: DesktopBridgeError | undefined = options.failingOperations?.[input.operation]
      if (failure !== undefined) throw failure
      // Every operation the registry sends answers null. The list operation is never sent by the registry.
      return null as never
    },
    publishUpdate: (update: ProviderSignInUpdate): void => {
      published.push(update)
    },
    openExternal: async (url: string): Promise<void> => {
      if (options.refuseOpen === true) throw new Error(`the shell refused ${url}`)
      openedUrls.push(url)
    },
    writeClipboard: (text: string): void => {
      copiedTexts.push(text)
    }
  })
  return { registry, requests, published, openedUrls, copiedTexts }
}

/** Delivers one update the way main does: the helper's frame, already split into update and page URL. */
function receiveFromHelper({
  registry,
  stage,
  provider = 'anthropic',
  method = 'browser_authorization',
  attemptId = ATTEMPT_ID,
  authorizationPageUrl = null,
  failureCode = null
}: ReceiveFromHelperOptions): void {
  registry.receiveUpdate({
    update: {
      attemptId,
      provider,
      method,
      stage,
      hasAuthorizationPage: authorizationPageUrl !== null,
      redirectUri: null,
      userCode: null,
      verificationUri: null,
      expiresInSeconds: null,
      subject: null,
      message: null,
      failureCode
    },
    authorizationPageUrl
  })
}

describe('AuthAttemptRegistry.start', () => {
  it('sends start_provider_sign_in with the attempt input when the window starts a sign-in', async () => {
    const harness: RegistryHarness = createHarness()

    const result: null = await harness.registry.start(BROWSER_START)

    expect(result).toBeNull()
    expect(harness.requests).toEqual([{ operation: 'start_provider_sign_in', payload: BROWSER_START }])
  })

  it('accepts an update that arrives while the start request is still in flight', async () => {
    const harness: RegistryHarness = createHarness({
      onRequest: (request: RecordedRequest): void => {
        if (request.operation !== 'start_provider_sign_in') return
        receiveFromHelper({
          registry: harness.registry,
          stage: 'browser_authorization',
          authorizationPageUrl: AUTHORIZE_URL
        })
      }
    })

    await harness.registry.start(BROWSER_START)

    expect(harness.published.map((update: ProviderSignInUpdate) => update.stage)).toEqual(['browser_authorization'])
  })

  it('forgets the attempt and rethrows when the helper refuses the start', async () => {
    const refusal = new DesktopBridgeError({ code: 'sign_in_in_progress', message: 'A sign-in is already running.' })
    const harness: RegistryHarness = createHarness({
      failingOperations: { start_provider_sign_in: refusal }
    })

    await expect(harness.registry.start(BROWSER_START)).rejects.toBe(refusal)
    receiveFromHelper({ registry: harness.registry, stage: 'browser_authorization', authorizationPageUrl: AUTHORIZE_URL })

    expect(harness.published).toEqual([])
    expect(harness.openedUrls).toEqual([])
  })
  it('asks the helper to cancel the attempt when the start request fails, so a late start cannot stay running', async () => {
    const timeout = new DesktopBridgeError({ code: 'helper_timeout', message: 'The Slo helper did not answer in time.' })
    const harness: RegistryHarness = createHarness({ failingOperations: { start_provider_sign_in: timeout } })

    await expect(harness.registry.start(BROWSER_START)).rejects.toBe(timeout)
    await Promise.resolve()

    expect(harness.requests).toEqual([
      { operation: 'start_provider_sign_in', payload: BROWSER_START },
      { operation: 'cancel_provider_sign_in', payload: { attemptId: ATTEMPT_ID } }
    ])
  })

  it('refuses a second start while an attempt is active and keeps the first attempt', async () => {
    const harness: RegistryHarness = createHarness()
    await harness.registry.start(BROWSER_START)

    await expect(harness.registry.start({ ...BROWSER_START, attemptId: OTHER_ATTEMPT_ID })).rejects.toMatchObject({
      code: 'sign_in_in_progress'
    })
    receiveFromHelper({ registry: harness.registry, stage: 'browser_authorization', authorizationPageUrl: AUTHORIZE_URL })

    expect(harness.requests).toEqual([{ operation: 'start_provider_sign_in', payload: BROWSER_START }])
    expect(harness.published.map((update: ProviderSignInUpdate) => update.attemptId)).toEqual([ATTEMPT_ID])
  })
})

describe('AuthAttemptRegistry.receiveUpdate', () => {
  it('drops an update whose attempt id is not the active attempt', async () => {
    const harness: RegistryHarness = createHarness()
    await harness.registry.start(BROWSER_START)

    receiveFromHelper({
      registry: harness.registry,
      stage: 'browser_authorization',
      attemptId: OTHER_ATTEMPT_ID,
      authorizationPageUrl: AUTHORIZE_URL
    })

    expect(harness.published).toEqual([])
    expect(harness.openedUrls).toEqual([])
  })

  it('publishes a browser update with hasAuthorizationPage true and without the authorize URL', async () => {
    const harness: RegistryHarness = createHarness()
    await harness.registry.start(BROWSER_START)

    receiveFromHelper({ registry: harness.registry, stage: 'browser_authorization', authorizationPageUrl: AUTHORIZE_URL })

    expect(harness.published).toEqual([
      expect.objectContaining({ attemptId: ATTEMPT_ID, stage: 'browser_authorization', hasAuthorizationPage: true })
    ])
    expect(JSON.stringify(harness.published)).not.toContain(AUTHORIZE_URL)
    expect(JSON.stringify(harness.published)).not.toContain('auth.example.test')
  })

  it('opens the authorize page once when the first browser update arrives', async () => {
    const harness: RegistryHarness = createHarness()
    await harness.registry.start(BROWSER_START)

    receiveFromHelper({ registry: harness.registry, stage: 'browser_authorization', authorizationPageUrl: AUTHORIZE_URL })

    await vi.waitFor(() => expect(harness.openedUrls).toEqual([AUTHORIZE_URL]))
  })

  it('does not open the authorize page again when a second browser update arrives', async () => {
    const harness: RegistryHarness = createHarness()
    await harness.registry.start(BROWSER_START)

    receiveFromHelper({ registry: harness.registry, stage: 'browser_authorization', authorizationPageUrl: AUTHORIZE_URL })
    receiveFromHelper({ registry: harness.registry, stage: 'browser_authorization', authorizationPageUrl: AUTHORIZE_URL })

    await vi.waitFor(() => expect(harness.published).toHaveLength(2))
    expect(harness.openedUrls).toEqual([AUTHORIZE_URL])
  })

  it('does not open a device verification page when the device update arrives', async () => {
    const harness: RegistryHarness = createHarness()
    await harness.registry.start({ attemptId: ATTEMPT_ID, provider: 'openai', method: 'device_authorization' })

    receiveFromHelper({
      registry: harness.registry,
      stage: 'device_authorization',
      provider: 'openai',
      method: 'device_authorization',
      authorizationPageUrl: DEVICE_PAGE_URL
    })

    expect(harness.published).toEqual([expect.objectContaining({ stage: 'device_authorization', hasAuthorizationPage: true })])
    expect(harness.openedUrls).toEqual([])
  })

  it('keeps the authorize page for later updates that carry no URL', async () => {
    const harness: RegistryHarness = createHarness()
    await harness.registry.start(BROWSER_START)
    receiveFromHelper({ registry: harness.registry, stage: 'browser_authorization', authorizationPageUrl: AUTHORIZE_URL })

    receiveFromHelper({ registry: harness.registry, stage: 'callback_unavailable' })

    expect(harness.published.at(-1)).toMatchObject({ stage: 'callback_unavailable', hasAuthorizationPage: true })
    await harness.registry.openAuthorizationPage({ attemptId: ATTEMPT_ID })
    expect(harness.openedUrls).toEqual([AUTHORIZE_URL, AUTHORIZE_URL])
  })

  it('stores no page URL that is not an external link and publishes hasAuthorizationPage false', async () => {
    const harness: RegistryHarness = createHarness()
    await harness.registry.start(BROWSER_START)

    receiveFromHelper({
      registry: harness.registry,
      stage: 'browser_authorization',
      authorizationPageUrl: 'javascript:alert(1)'
    })

    expect(harness.published).toEqual([expect.objectContaining({ hasAuthorizationPage: false })])
    expect(harness.openedUrls).toEqual([])
    await expect(harness.registry.openAuthorizationPage({ attemptId: ATTEMPT_ID })).rejects.toMatchObject({
      code: 'authorization_page_unavailable',
      message: NO_PAGE_MESSAGE
    })
  })

  it('stores no mail link as a sign-in page, because only web pages are opened', async () => {
    const harness: RegistryHarness = createHarness()
    await harness.registry.start(BROWSER_START)

    receiveFromHelper({
      registry: harness.registry,
      stage: 'browser_authorization',
      authorizationPageUrl: 'mailto:someone@example.test?subject=sign-in'
    })

    expect(harness.published).toEqual([expect.objectContaining({ hasAuthorizationPage: false })])
    expect(harness.openedUrls).toEqual([])
  })

  it('logs a failed automatic open without the authorize URL', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => undefined)
    const harness: RegistryHarness = createHarness({ refuseOpen: true })
    await harness.registry.start(BROWSER_START)

    receiveFromHelper({ registry: harness.registry, stage: 'browser_authorization', authorizationPageUrl: AUTHORIZE_URL })

    await vi.waitFor(() => expect(consoleError).toHaveBeenCalledWith(COULD_NOT_OPEN_MESSAGE))
    expect(JSON.stringify(consoleError.mock.calls)).not.toContain(AUTHORIZE_URL)
    expect(JSON.stringify(consoleError.mock.calls)).not.toContain('auth.example.test')
  })

  it('forgets the attempt when it succeeds, so later updates for it are dropped', async () => {
    const harness: RegistryHarness = createHarness()
    await harness.registry.start(BROWSER_START)
    receiveFromHelper({ registry: harness.registry, stage: 'browser_authorization', authorizationPageUrl: AUTHORIZE_URL })

    receiveFromHelper({ registry: harness.registry, stage: 'succeeded' })
    receiveFromHelper({ registry: harness.registry, stage: 'verifying' })

    expect(harness.published.map((update: ProviderSignInUpdate) => update.stage)).toEqual([
      'browser_authorization',
      'succeeded'
    ])
    expect(harness.published.at(-1)).toMatchObject({ stage: 'succeeded', hasAuthorizationPage: false })
    await expect(harness.registry.openAuthorizationPage({ attemptId: ATTEMPT_ID })).rejects.toMatchObject({
      code: 'authorization_page_unavailable'
    })
  })

  it('forgets the attempt when it fails, so later updates for it are dropped', async () => {
    const harness: RegistryHarness = createHarness()
    await harness.registry.start(BROWSER_START)

    receiveFromHelper({ registry: harness.registry, stage: 'failed', failureCode: 'token_rejected' })
    receiveFromHelper({ registry: harness.registry, stage: 'browser_authorization', authorizationPageUrl: AUTHORIZE_URL })

    expect(harness.published.map((update: ProviderSignInUpdate) => update.stage)).toEqual(['failed'])
    expect(harness.openedUrls).toEqual([])
  })
})

describe('AuthAttemptRegistry.openAuthorizationPage and copyAuthorizationLink', () => {
  it('opens the held authorize page again when the window asks', async () => {
    const harness: RegistryHarness = createHarness()
    await harness.registry.start(BROWSER_START)
    receiveFromHelper({ registry: harness.registry, stage: 'browser_authorization', authorizationPageUrl: AUTHORIZE_URL })

    const result: null = await harness.registry.openAuthorizationPage({ attemptId: ATTEMPT_ID })

    expect(result).toBeNull()
    await vi.waitFor(() => expect(harness.openedUrls).toEqual([AUTHORIZE_URL, AUTHORIZE_URL]))
  })

  it('throws authorization_page_unavailable to open when no attempt is active', async () => {
    const harness: RegistryHarness = createHarness()

    await expect(harness.registry.openAuthorizationPage({ attemptId: ATTEMPT_ID })).rejects.toMatchObject({
      code: 'authorization_page_unavailable',
      message: NO_PAGE_MESSAGE
    })
    expect(harness.openedUrls).toEqual([])
  })

  it('throws authorization_page_unavailable to open when the id is not the active attempt', async () => {
    const harness: RegistryHarness = createHarness()
    await harness.registry.start(BROWSER_START)
    receiveFromHelper({ registry: harness.registry, stage: 'browser_authorization', authorizationPageUrl: AUTHORIZE_URL })

    await expect(harness.registry.openAuthorizationPage({ attemptId: OTHER_ATTEMPT_ID })).rejects.toMatchObject({
      code: 'authorization_page_unavailable'
    })
  })

  it('throws authorization_page_unavailable to open when the attempt holds no page', async () => {
    const harness: RegistryHarness = createHarness()
    await harness.registry.start(BROWSER_START)
    receiveFromHelper({ registry: harness.registry, stage: 'verifying' })

    await expect(harness.registry.openAuthorizationPage({ attemptId: ATTEMPT_ID })).rejects.toMatchObject({
      code: 'authorization_page_unavailable'
    })
    expect(harness.openedUrls).toEqual([])
  })

  it('copies the held authorize URL when the window asks', async () => {
    const harness: RegistryHarness = createHarness()
    await harness.registry.start(BROWSER_START)
    receiveFromHelper({ registry: harness.registry, stage: 'browser_authorization', authorizationPageUrl: AUTHORIZE_URL })

    const result: null = harness.registry.copyAuthorizationLink({ attemptId: ATTEMPT_ID })

    expect(result).toBeNull()
    expect(harness.copiedTexts).toEqual([AUTHORIZE_URL])
  })

  it('copies the device verification page when the device attempt holds one', async () => {
    const harness: RegistryHarness = createHarness()
    await harness.registry.start({ attemptId: ATTEMPT_ID, provider: 'openai', method: 'device_authorization' })
    receiveFromHelper({
      registry: harness.registry,
      stage: 'device_authorization',
      provider: 'openai',
      method: 'device_authorization',
      authorizationPageUrl: DEVICE_PAGE_URL
    })

    harness.registry.copyAuthorizationLink({ attemptId: ATTEMPT_ID })

    expect(harness.copiedTexts).toEqual([DEVICE_PAGE_URL])
  })

  it('throws authorization_page_unavailable to copy when no attempt is active', async () => {
    const harness: RegistryHarness = createHarness()
    let thrown: unknown = null

    try {
      harness.registry.copyAuthorizationLink({ attemptId: ATTEMPT_ID })
    } catch (error: unknown) {
      thrown = error
    }

    expect(thrown).toBeInstanceOf(DesktopBridgeError)
    expect(thrown).toMatchObject({ code: 'authorization_page_unavailable', message: NO_PAGE_MESSAGE })
    expect(harness.copiedTexts).toEqual([])
  })
})

describe('AuthAttemptRegistry.submitResponse and cancel', () => {
  it('forwards the authorization response to submit_authorization_response', async () => {
    const harness: RegistryHarness = createHarness()
    const input = { attemptId: ATTEMPT_ID, authorizationResponse: 'pasted-code#pasted-state' }

    const result: null = await harness.registry.submitResponse(input)

    expect(result).toBeNull()
    expect(harness.requests).toEqual([{ operation: 'submit_authorization_response', payload: input }])
  })

  it('forgets the attempt and sends cancel_provider_sign_in when the window cancels', async () => {
    const harness: RegistryHarness = createHarness()
    await harness.registry.start(BROWSER_START)
    receiveFromHelper({ registry: harness.registry, stage: 'browser_authorization', authorizationPageUrl: AUTHORIZE_URL })
    const publishedBeforeCancel: number = harness.published.length

    await harness.registry.cancel({ attemptId: ATTEMPT_ID })
    receiveFromHelper({ registry: harness.registry, stage: 'succeeded' })

    expect(harness.requests.at(-1)).toEqual({ operation: 'cancel_provider_sign_in', payload: { attemptId: ATTEMPT_ID } })
    expect(harness.published).toHaveLength(publishedBeforeCancel)
    await expect(harness.registry.openAuthorizationPage({ attemptId: ATTEMPT_ID })).rejects.toMatchObject({
      code: 'authorization_page_unavailable'
    })
  })

  it('leaves the active attempt alone when cancel names another attempt', async () => {
    const harness: RegistryHarness = createHarness()
    await harness.registry.start(BROWSER_START)

    await harness.registry.cancel({ attemptId: OTHER_ATTEMPT_ID })
    receiveFromHelper({ registry: harness.registry, stage: 'verifying' })

    expect(harness.requests.at(-1)).toEqual({
      operation: 'cancel_provider_sign_in',
      payload: { attemptId: OTHER_ATTEMPT_ID }
    })
    expect(harness.published.map((update: ProviderSignInUpdate) => update.stage)).toEqual(['verifying'])
  })
})

describe('AuthAttemptRegistry.helperStopped', () => {
  it('publishes helper_unavailable for the active attempt and forgets it', async () => {
    const harness: RegistryHarness = createHarness()
    await harness.registry.start(BROWSER_START)
    receiveFromHelper({ registry: harness.registry, stage: 'browser_authorization', authorizationPageUrl: AUTHORIZE_URL })

    harness.registry.helperStopped()

    expect(harness.published.at(-1)).toEqual({
      attemptId: ATTEMPT_ID,
      provider: 'anthropic',
      method: 'browser_authorization',
      stage: 'failed',
      hasAuthorizationPage: false,
      redirectUri: null,
      userCode: null,
      verificationUri: null,
      expiresInSeconds: null,
      subject: null,
      message: HELPER_STOPPED_MESSAGE,
      failureCode: 'helper_unavailable'
    })
    await expect(harness.registry.openAuthorizationPage({ attemptId: ATTEMPT_ID })).rejects.toMatchObject({
      code: 'authorization_page_unavailable'
    })
  })

  it('publishes nothing when no attempt is active', () => {
    const harness: RegistryHarness = createHarness()

    harness.registry.helperStopped()

    expect(harness.published).toEqual([])
  })
})

describe('AuthAttemptRegistry.releaseAll', () => {
  it('sends cancel_provider_sign_in for the active attempt and forgets it', async () => {
    const harness: RegistryHarness = createHarness()
    await harness.registry.start(BROWSER_START)

    await harness.registry.releaseAll()
    receiveFromHelper({ registry: harness.registry, stage: 'verifying' })

    expect(harness.requests.at(-1)).toEqual({ operation: 'cancel_provider_sign_in', payload: { attemptId: ATTEMPT_ID } })
    expect(harness.published).toEqual([])
  })

  it('resolves without throwing when the cancel fails, and logs no attempt input', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => undefined)
    const harness: RegistryHarness = createHarness({
      failingOperations: {
        cancel_provider_sign_in: new DesktopBridgeError({ code: 'helper_unavailable', message: 'The Slo helper is not running.' })
      }
    })
    await harness.registry.start(BROWSER_START)

    await expect(harness.registry.releaseAll()).resolves.toBeUndefined()

    expect(consoleError).toHaveBeenCalledTimes(1)
    expect(JSON.stringify(consoleError.mock.calls)).not.toContain(ATTEMPT_ID)
  })

  it('sends nothing when no attempt is active', async () => {
    const harness: RegistryHarness = createHarness()

    await harness.registry.releaseAll()

    expect(harness.requests).toEqual([])
  })
})
