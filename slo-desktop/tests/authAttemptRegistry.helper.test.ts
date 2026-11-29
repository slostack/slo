import { fileURLToPath } from 'node:url'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { AuthAttemptRegistry } from '../src/main/auth/authAttemptRegistry'
import type { HelperEventFrame } from '../src/main/helper/helperContract'
import { SloHelperProcess, type HelperCommand } from '../src/main/helper/sloHelperProcess'
import type { ProviderSignInUpdate } from '../src/shared/contract'

/**
 * 113.a.2.8 §9.7 through a real `SloHelperProcess`: the child is `fake-helper.mjs sign-in`, which speaks
 * the helper's wire shape. Only the shell and the clipboard are recorded doubles.
 */

const FAKE_HELPER_PATH: string = fileURLToPath(new URL('./fixtures/fake-helper.mjs', import.meta.url))
/** Must match the fixture's `authorization_page_url`. */
const AUTHORIZE_URL = 'https://auth.example.test/oauth/authorize?client_id=slo&state=one-time-state'
const ATTEMPT_ID = '3f2a9c1e-7b4d-4e8a-9c6f-1a2b3c4d5e6f'

interface SignInHarness {
  readonly registry: AuthAttemptRegistry
  readonly helper: SloHelperProcess
  readonly published: ProviderSignInUpdate[]
  readonly openedUrls: string[]
}

const startedHelpers: SloHelperProcess[] = []

afterEach(async () => {
  vi.restoreAllMocks()
  await Promise.all(startedHelpers.splice(0).map((helper: SloHelperProcess) => helper.stop()))
})

/**
 * Starts the sign-in fixture and wires it as main does: authentication frames go to the registry, and a
 * helper exit fails the active attempt. The registry and the helper refer to each other, which is safe
 * because no frame or exit arrives before `start()`.
 */
function startSignInHarness(): SignInHarness {
  const published: ProviderSignInUpdate[] = []
  const openedUrls: string[] = []
  const command: HelperCommand = { executable: process.execPath, args: [FAKE_HELPER_PATH, 'sign-in'] }
  const helper: SloHelperProcess = new SloHelperProcess({
    command,
    onEvent: (frame: HelperEventFrame): void => {
      if (frame.kind !== 'authentication') return
      registry.receiveUpdate({ update: frame.update, authorizationPageUrl: frame.authorizationPageUrl })
    },
    onExit: (): void => {
      registry.helperStopped()
    }
  })
  const registry: AuthAttemptRegistry = new AuthAttemptRegistry({
    request: (input) => helper.request(input),
    publishUpdate: (update: ProviderSignInUpdate): void => {
      published.push(update)
    },
    openExternal: async (url: string): Promise<void> => {
      openedUrls.push(url)
    },
    writeClipboard: (): void => undefined
  })
  helper.start()
  startedHelpers.push(helper)
  return { registry, helper, published, openedUrls }
}

describe('AuthAttemptRegistry with the sign-in helper', () => {
  it('opens the authorize page and publishes hasAuthorizationPage true when the helper starts a browser sign-in', async () => {
    const { registry, published, openedUrls } = startSignInHarness()

    await registry.start({ attemptId: ATTEMPT_ID, provider: 'anthropic', method: 'browser_authorization' })

    await vi.waitFor(() => expect(openedUrls).toEqual([AUTHORIZE_URL]))
    expect(published).toEqual([
      expect.objectContaining({
        attemptId: ATTEMPT_ID,
        provider: 'anthropic',
        method: 'browser_authorization',
        stage: 'browser_authorization',
        hasAuthorizationPage: true
      })
    ])
    expect(JSON.stringify(published)).not.toContain('auth.example.test')
  })

  it('publishes helper_unavailable for the active attempt when the helper stops', async () => {
    const { registry, helper, published } = startSignInHarness()
    await registry.start({ attemptId: ATTEMPT_ID, provider: 'anthropic', method: 'browser_authorization' })
    await vi.waitFor(() => expect(published).toHaveLength(1))

    await helper.stop()

    await vi.waitFor(() => expect(published).toHaveLength(2))
    expect(published.at(-1)).toMatchObject({
      attemptId: ATTEMPT_ID,
      provider: 'anthropic',
      method: 'browser_authorization',
      stage: 'failed',
      hasAuthorizationPage: false,
      failureCode: 'helper_unavailable',
      message: 'The Slo helper stopped. Start sign-in again.'
    })
  })

  it('answers submitResponse and cancel with null when the helper accepts them', async () => {
    const { registry } = startSignInHarness()
    await registry.start({ attemptId: ATTEMPT_ID, provider: 'anthropic', method: 'browser_authorization' })

    await expect(registry.submitResponse({ attemptId: ATTEMPT_ID, authorizationResponse: 'pasted-code' })).resolves.toBeNull()
    await expect(registry.cancel({ attemptId: ATTEMPT_ID })).resolves.toBeNull()
  })

  it('decodes the provider rows the helper answers for list_provider_authentications', async () => {
    const { helper } = startSignInHarness()

    const providers = await helper.request({ operation: 'list_provider_authentications', payload: {} })

    expect(providers).toEqual([
      {
        provider: 'anthropic',
        displayName: 'Anthropic',
        methods: ['browser_authorization', 'api_key'],
        state: 'signed_out',
        source: null,
        authType: null,
        subject: null,
        expiresAt: null,
        notice: null
      }
    ])
  })
})
