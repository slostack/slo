// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'
import { ProviderSignInFlow, type ProviderSignInView } from '../src/renderer/src/auth/providerSignInFlow'
import {
  DesktopBridgeError,
  type ProviderAuthentication,
  type ProviderSignInUpdate,
  type SignInFailureCode,
  type SignInStage
} from '../src/shared/contract'
import { buildProviderAuthentication, createScriptedBridge, type ScriptedDesktopBridge } from './fixtures/scriptedDesktopBridge'

/**
 * 113.a.2.8 §9.8 and A1–A12: the sign-in state machine behind the provider dialog. The flow talks to the
 * scripted bridge (the process boundary) and reports each view through `onChange`.
 */

const ATTEMPT_IDS: readonly string[] = [
  '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f01',
  '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f02',
  '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f03'
]
const [FIRST_ATTEMPT, SECOND_ATTEMPT] = ATTEMPT_IDS
const PREPARING: string = 'Preparing sign-in instructions…'
const WAITING: string = 'Waiting for approval…'
const SUBMITTED: string = 'Response submitted; waiting for the provider…'
const UPDATE_SLO: string = 'This Slo version cannot sign in from the desktop. Update Slo.'
const API_KEY_REQUIRED: string = 'API key is required.'
const HELPER_STOPPED: string = 'The Slo helper stopped. Start sign-in again.'

const ANTHROPIC: ProviderAuthentication = buildProviderAuthentication({ provider: 'anthropic' })
const OPENAI: ProviderAuthentication = buildProviderAuthentication({ provider: 'openai' })
const KIMI: ProviderAuthentication = buildProviderAuthentication({ provider: 'kimi_for_coding' })
const OPENROUTER: ProviderAuthentication = buildProviderAuthentication({ provider: 'openrouter' })
const ALL_PROVIDERS: readonly ProviderAuthentication[] = [ANTHROPIC, OPENAI, KIMI, OPENROUTER]

interface FlowHarness {
  readonly flow: ProviderSignInFlow
  readonly scripted: ScriptedDesktopBridge
  /** Every view the flow reported, in order. */
  readonly views: ProviderSignInView[]
}

function createHarness({ providers = ALL_PROVIDERS }: { readonly providers?: readonly ProviderAuthentication[] } = {}): FlowHarness {
  const scripted: ScriptedDesktopBridge = createScriptedBridge({ sessions: [] })
  scripted.script.providerAuthentications = [...providers]
  const views: ProviderSignInView[] = []
  let nextAttempt: number = 0
  const flow: ProviderSignInFlow = new ProviderSignInFlow({
    bridge: scripted.bridge,
    onChange: (view: ProviderSignInView): void => {
      views.push(view)
    },
    createAttemptId: (): string => {
      const attemptId: string = ATTEMPT_IDS[nextAttempt]
      nextAttempt += 1
      return attemptId
    }
  })
  return { flow, scripted, views }
}

function updateOf(input: {
  readonly attemptId: string
  readonly stage: SignInStage
  readonly provider?: ProviderAuthentication['provider']
  readonly method?: ProviderSignInUpdate['method']
  readonly hasAuthorizationPage?: boolean
  readonly redirectUri?: string | null
  readonly userCode?: string | null
  readonly verificationUri?: string | null
  readonly expiresInSeconds?: number | null
  readonly subject?: string | null
  readonly message?: string | null
  readonly failureCode?: SignInFailureCode | null
}): ProviderSignInUpdate {
  return {
    attemptId: input.attemptId,
    provider: input.provider ?? 'anthropic',
    method: input.method ?? 'browser_authorization',
    stage: input.stage,
    hasAuthorizationPage: input.hasAuthorizationPage ?? false,
    redirectUri: input.redirectUri ?? null,
    userCode: input.userCode ?? null,
    verificationUri: input.verificationUri ?? null,
    expiresInSeconds: input.expiresInSeconds ?? null,
    subject: input.subject ?? null,
    message: input.message ?? null,
    failureCode: input.failureCode ?? null
  }
}

/** Opens the dialog and picks a provider, the way a user does before a sign-in method. */
async function openAndChoose({ harness, provider }: { readonly harness: FlowHarness; readonly provider: ProviderAuthentication['provider'] }): Promise<void> {
  await harness.flow.open()
  harness.flow.chooseProvider({ provider })
}

describe('ProviderSignInFlow.open (113.a.2.8 A2)', () => {
  it('shows the providers view with no list while the helper is read, then the list', async () => {
    const harness: FlowHarness = createHarness()

    const opening: Promise<void> = harness.flow.open()
    expect(harness.flow.view()).toEqual({ kind: 'providers', providers: null, errorMessage: null })
    await opening

    expect(harness.flow.view()).toEqual({ kind: 'providers', providers: ALL_PROVIDERS, errorMessage: null })
  })

  it('shows the update-Slo copy when the helper does not know the sign-in operations', async () => {
    const harness: FlowHarness = createHarness()
    harness.scripted.script.listProviderAuthentications = async (): Promise<ProviderAuthentication[]> => {
      throw new DesktopBridgeError({ code: 'unknown_operation', message: 'Unknown operation.' })
    }

    await harness.flow.open()

    expect(harness.flow.view()).toEqual({ kind: 'providers', providers: null, errorMessage: UPDATE_SLO })
  })

  it('shows the helper message of any other read failure as the list error', async () => {
    const harness: FlowHarness = createHarness()
    harness.scripted.script.listProviderAuthentications = async (): Promise<ProviderAuthentication[]> => {
      throw new DesktopBridgeError({ code: 'helper_unavailable', message: 'The Slo helper stopped.' })
    }

    await harness.flow.open()

    expect(harness.flow.view()).toMatchObject({ kind: 'providers', errorMessage: 'The Slo helper stopped.' })
  })
})

describe('ProviderSignInFlow.chooseProvider (113.a.2.8 A3)', () => {
  it('offers the method step for a provider with browser or device sign-in', async () => {
    const harness: FlowHarness = createHarness()

    await openAndChoose({ harness, provider: 'openai' })

    expect(harness.flow.view()).toMatchObject({ kind: 'methods', provider: { provider: 'openai', methods: ['browser_authorization', 'device_authorization', 'api_key'] } })
  })

  it.each([
    { provider: 'kimi_for_coding' as const },
    { provider: 'openrouter' as const }
  ])('goes straight to the API-key step for $provider, which offers only an API key', async ({ provider }) => {
    const harness: FlowHarness = createHarness()

    await openAndChoose({ harness, provider })

    expect(harness.flow.view()).toMatchObject({ kind: 'api-key', provider: { provider }, busy: false, message: null })
  })

  it('does nothing for a provider the helper did not list', async () => {
    const harness: FlowHarness = createHarness({ providers: [OPENAI] })
    await harness.flow.open()

    harness.flow.chooseProvider({ provider: 'anthropic' })

    expect(harness.flow.view()).toMatchObject({ kind: 'providers', providers: [OPENAI] })
  })
})

describe('ProviderSignInFlow.chooseMethod (113.a.2.8 §4.4, §4.5)', () => {
  it('starts a browser attempt with a new attempt id and shows the preparing text', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'anthropic' })

    await harness.flow.chooseMethod({ method: 'browser_authorization' })

    expect(harness.scripted.callsTo('startProviderSignIn')).toEqual([
      { method: 'startProviderSignIn', input: { attemptId: FIRST_ATTEMPT, provider: 'anthropic', method: 'browser_authorization' } }
    ])
    expect(harness.flow.view()).toMatchObject({
      kind: 'browser',
      attemptId: FIRST_ATTEMPT,
      hasAuthorizationPage: false,
      redirectUri: null,
      callbackUnavailable: false,
      responseSubmitted: false,
      failed: false,
      message: PREPARING
    })
  })

  it('starts a device attempt and shows the preparing text', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'openai' })

    await harness.flow.chooseMethod({ method: 'device_authorization' })

    expect(harness.scripted.callsTo('startProviderSignIn')[0].input).toEqual({
      attemptId: FIRST_ATTEMPT,
      provider: 'openai',
      method: 'device_authorization'
    })
    expect(harness.flow.view()).toMatchObject({ kind: 'device', attemptId: FIRST_ATTEMPT, userCode: null, failed: false, message: PREPARING })
  })

  it('shows a start refusal in the attempt view and marks the attempt failed', async () => {
    const harness: FlowHarness = createHarness()
    harness.scripted.script.startProviderSignIn = async (): Promise<void> => {
      throw new DesktopBridgeError({ code: 'helper_unavailable', message: HELPER_STOPPED })
    }
    await openAndChoose({ harness, provider: 'anthropic' })

    await harness.flow.chooseMethod({ method: 'browser_authorization' })

    expect(harness.flow.view()).toMatchObject({ kind: 'browser', failed: true, message: HELPER_STOPPED })
  })

  it('shows the API-key step when the API-key method is chosen', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'anthropic' })

    await harness.flow.chooseMethod({ method: 'api_key' })

    expect(harness.flow.view()).toMatchObject({ kind: 'api-key', provider: { provider: 'anthropic' }, busy: false })
    expect(harness.scripted.callsTo('startProviderSignIn')).toHaveLength(0)
  })
})

describe('ProviderSignInFlow.submitApiKey (113.a.2.8 §4.2, A4, A5, A12)', () => {
  const API_KEY: string = 'sk-kimi-test-key-123'

  it('refuses a blank key with the required message and calls no helper', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'kimi_for_coding' })

    await harness.flow.submitApiKey({ apiKey: '   ' })

    expect(harness.flow.view()).toMatchObject({ kind: 'api-key', busy: false, message: API_KEY_REQUIRED })
    expect(harness.scripted.callsTo('startProviderSignIn')).toHaveLength(0)
  })

  it('sends the key as typed in a new attempt and stays busy until the helper reports', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'kimi_for_coding' })

    await harness.flow.submitApiKey({ apiKey: API_KEY })

    expect(harness.scripted.callsTo('startProviderSignIn')).toEqual([
      {
        method: 'startProviderSignIn',
        input: { attemptId: FIRST_ATTEMPT, provider: 'kimi_for_coding', method: 'api_key', apiKey: API_KEY }
      }
    ])
    expect(harness.flow.view()).toMatchObject({ kind: 'api-key', busy: true, message: null })
  })

  it('keeps the key out of every view the flow reports', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'kimi_for_coding' })

    await harness.flow.submitApiKey({ apiKey: API_KEY })
    harness.flow.receiveUpdate(updateOf({ attemptId: FIRST_ATTEMPT, stage: 'succeeded', provider: 'kimi_for_coding', method: 'api_key', message: 'API key saved.' }))

    expect(harness.views.some((view: ProviderSignInView): boolean => JSON.stringify(view).includes(API_KEY))).toBe(false)
    expect(harness.flow.view()).toMatchObject({ kind: 'succeeded', message: 'API key saved.' })
  })

  it('shows the refusal in the API-key step and stops busy when the save is refused', async () => {
    const harness: FlowHarness = createHarness()
    harness.scripted.script.startProviderSignIn = async (): Promise<void> => {
      throw new DesktopBridgeError({ code: 'credential_store_unavailable', message: 'Slo could not save the credential. Check the Slo credentials file.' })
    }
    await openAndChoose({ harness, provider: 'kimi_for_coding' })

    await harness.flow.submitApiKey({ apiKey: API_KEY })

    expect(harness.flow.view()).toMatchObject({
      kind: 'api-key',
      busy: false,
      message: 'Slo could not save the credential. Check the Slo credentials file.'
    })
  })

  it('ignores a second submit while the first one is busy', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'kimi_for_coding' })

    await harness.flow.submitApiKey({ apiKey: API_KEY })
    await harness.flow.submitApiKey({ apiKey: API_KEY })

    expect(harness.scripted.callsTo('startProviderSignIn')).toHaveLength(1)
  })
})

describe('ProviderSignInFlow.receiveUpdate (113.a.2.8 §4, A6–A9, A11)', () => {
  it('shows the page-ready state with the redirect URI and no authorization URL', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'anthropic' })
    await harness.flow.chooseMethod({ method: 'browser_authorization' })

    harness.flow.receiveUpdate(
      updateOf({ attemptId: FIRST_ATTEMPT, stage: 'browser_authorization', hasAuthorizationPage: true, redirectUri: 'http://127.0.0.1:53692/callback' })
    )

    expect(harness.flow.view()).toMatchObject({
      kind: 'browser',
      hasAuthorizationPage: true,
      redirectUri: 'http://127.0.0.1:53692/callback',
      message: WAITING
    })
    expect(JSON.stringify(harness.flow.view())).not.toContain('https://')
  })

  it('shows the user code, the verification URI and the expiry for a device sign-in', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'openai' })
    await harness.flow.chooseMethod({ method: 'device_authorization' })

    harness.flow.receiveUpdate(
      updateOf({
        attemptId: FIRST_ATTEMPT,
        stage: 'device_authorization',
        method: 'device_authorization',
        provider: 'openai',
        userCode: 'ABCD-1234',
        verificationUri: 'https://auth.openai.com/codex/device',
        expiresInSeconds: 900
      })
    )

    expect(harness.flow.view()).toMatchObject({
      kind: 'device',
      userCode: 'ABCD-1234',
      verificationUri: 'https://auth.openai.com/codex/device',
      expiresInSeconds: 900,
      failed: false,
      message: WAITING
    })
  })

  it('marks the callback unavailable and keeps the attempt open for a pasted response', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'anthropic' })
    await harness.flow.chooseMethod({ method: 'browser_authorization' })

    harness.flow.receiveUpdate(updateOf({ attemptId: FIRST_ATTEMPT, stage: 'callback_unavailable' }))
    await harness.flow.submitAuthorizationResponse({ authorizationResponse: 'code#state' })

    expect(harness.flow.view()).toMatchObject({ kind: 'browser', callbackUnavailable: true, responseSubmitted: true })
    expect(harness.scripted.callsTo('submitAuthorizationResponse')).toHaveLength(1)
  })

  it('ends in the succeeded view with the subject and the helper message', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'anthropic' })
    await harness.flow.chooseMethod({ method: 'browser_authorization' })

    harness.flow.receiveUpdate(updateOf({ attemptId: FIRST_ATTEMPT, stage: 'succeeded', subject: 'user@example.com', message: 'Signed in.' }))

    expect(harness.flow.view()).toEqual({
      kind: 'succeeded',
      provider: ANTHROPIC,
      subject: 'user@example.com',
      message: 'Signed in.'
    })
  })

  it('shows the message of a failed update in the attempt view and marks it failed', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'openai' })
    await harness.flow.chooseMethod({ method: 'device_authorization' })

    harness.flow.receiveUpdate(
      updateOf({
        attemptId: FIRST_ATTEMPT,
        stage: 'failed',
        provider: 'openai',
        method: 'device_authorization',
        failureCode: 'device_expired',
        message: 'Device sign-in expired. Use Back to start a new attempt.'
      })
    )

    expect(harness.flow.view()).toMatchObject({
      kind: 'device',
      failed: true,
      message: 'Device sign-in expired. Use Back to start a new attempt.'
    })
  })

  it('shows the helper_unavailable message when the helper stopped during the attempt', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'anthropic' })
    await harness.flow.chooseMethod({ method: 'browser_authorization' })

    harness.flow.receiveUpdate(updateOf({ attemptId: FIRST_ATTEMPT, stage: 'failed', failureCode: 'helper_unavailable', message: HELPER_STOPPED }))

    expect(harness.flow.view()).toMatchObject({ kind: 'browser', failed: true, message: HELPER_STOPPED })
  })

  it('shows the verifying message in the API-key step while OpenRouter checks the key', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'openrouter' })
    await harness.flow.submitApiKey({ apiKey: 'sk-or-test' })

    harness.flow.receiveUpdate(updateOf({ attemptId: FIRST_ATTEMPT, stage: 'verifying', provider: 'openrouter', method: 'api_key', message: 'Verifying OpenRouter key…' }))

    expect(harness.flow.view()).toMatchObject({ kind: 'api-key', busy: true, message: 'Verifying OpenRouter key…' })
  })

  it('ends an API-key attempt with its failure message and stops busy', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'openrouter' })
    await harness.flow.submitApiKey({ apiKey: 'sk-or-test' })

    harness.flow.receiveUpdate(
      updateOf({
        attemptId: FIRST_ATTEMPT,
        stage: 'failed',
        provider: 'openrouter',
        method: 'api_key',
        failureCode: 'openrouter_not_verified',
        message: 'OpenRouter did not accept this key.'
      })
    )

    expect(harness.flow.view()).toMatchObject({ kind: 'api-key', busy: false, message: 'OpenRouter did not accept this key.' })
  })

  it('ignores an update for another attempt', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'anthropic' })
    await harness.flow.chooseMethod({ method: 'browser_authorization' })
    const before: ProviderSignInView = harness.flow.view()

    harness.flow.receiveUpdate(updateOf({ attemptId: SECOND_ATTEMPT, stage: 'failed', failureCode: 'sign_in_failed', message: 'Other attempt.' }))

    expect(harness.flow.view()).toEqual(before)
  })

  it('ignores updates that arrive after the attempt was cancelled', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'anthropic' })
    await harness.flow.chooseMethod({ method: 'browser_authorization' })
    await harness.flow.back()

    harness.flow.receiveUpdate(updateOf({ attemptId: FIRST_ATTEMPT, stage: 'succeeded', subject: 'late@example.com', message: 'Signed in.' }))

    expect(harness.flow.view()).toMatchObject({ kind: 'methods', provider: { provider: 'anthropic' } })
  })
})

describe('ProviderSignInFlow.submitAuthorizationResponse (113.a.2.8 §4.4, A7)', () => {
  const RESPONSE: string = 'auth-code-value#state-value'

  it('sends the pasted response once and marks it submitted', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'anthropic' })
    await harness.flow.chooseMethod({ method: 'browser_authorization' })

    await harness.flow.submitAuthorizationResponse({ authorizationResponse: RESPONSE })

    expect(harness.scripted.callsTo('submitAuthorizationResponse')).toEqual([
      { method: 'submitAuthorizationResponse', input: { attemptId: FIRST_ATTEMPT, authorizationResponse: RESPONSE } }
    ])
    expect(harness.flow.view()).toMatchObject({ kind: 'browser', responseSubmitted: true, message: SUBMITTED })
  })

  it('sends no second response for the same attempt', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'anthropic' })
    await harness.flow.chooseMethod({ method: 'browser_authorization' })

    await harness.flow.submitAuthorizationResponse({ authorizationResponse: RESPONSE })
    await harness.flow.submitAuthorizationResponse({ authorizationResponse: RESPONSE })

    expect(harness.scripted.callsTo('submitAuthorizationResponse')).toHaveLength(1)
  })

  it('shows the refusal and marks the attempt failed when the helper refuses the response', async () => {
    const harness: FlowHarness = createHarness()
    harness.scripted.script.submitAuthorizationResponse = async (): Promise<void> => {
      throw new DesktopBridgeError({ code: 'sign_in_not_found', message: 'No browser sign-in is waiting for a response.' })
    }
    await openAndChoose({ harness, provider: 'anthropic' })
    await harness.flow.chooseMethod({ method: 'browser_authorization' })

    await harness.flow.submitAuthorizationResponse({ authorizationResponse: RESPONSE })

    expect(harness.flow.view()).toMatchObject({
      kind: 'browser',
      failed: true,
      message: 'No browser sign-in is waiting for a response.'
    })
  })

  it('sends nothing for a blank response', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'anthropic' })
    await harness.flow.chooseMethod({ method: 'browser_authorization' })

    await harness.flow.submitAuthorizationResponse({ authorizationResponse: '  ' })

    expect(harness.scripted.callsTo('submitAuthorizationResponse')).toHaveLength(0)
  })

  it('sends nothing for a device attempt, which has no paste box', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'openai' })
    await harness.flow.chooseMethod({ method: 'device_authorization' })

    await harness.flow.submitAuthorizationResponse({ authorizationResponse: RESPONSE })

    expect(harness.scripted.callsTo('submitAuthorizationResponse')).toHaveLength(0)
  })
})

describe('ProviderSignInFlow page actions (113.a.2.8 §4.4, §4.5, A6, A8)', () => {
  it('asks main to open the page of the active attempt, and nothing else', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'openai' })
    await harness.flow.chooseMethod({ method: 'device_authorization' })

    await harness.flow.openAuthorizationPage()

    expect(harness.scripted.callsTo('openAuthorizationPage')).toEqual([
      { method: 'openAuthorizationPage', input: { attemptId: FIRST_ATTEMPT } }
    ])
  })

  it('asks main to copy the authorization link of the active attempt', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'anthropic' })
    await harness.flow.chooseMethod({ method: 'browser_authorization' })

    await harness.flow.copyAuthorizationLink()

    expect(harness.scripted.callsTo('copyAuthorizationLink')).toEqual([
      { method: 'copyAuthorizationLink', input: { attemptId: FIRST_ATTEMPT } }
    ])
  })

  it('copies the device code through copyText', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'openai' })
    await harness.flow.chooseMethod({ method: 'device_authorization' })
    harness.flow.receiveUpdate(updateOf({ attemptId: FIRST_ATTEMPT, stage: 'device_authorization', method: 'device_authorization', provider: 'openai', userCode: 'ABCD-1234' }))

    await harness.flow.copyUserCode()

    expect(harness.scripted.callsTo('copyText')).toEqual([{ method: 'copyText', input: { text: 'ABCD-1234' } }])
  })

  it('shows a page action refusal as the message and keeps the attempt running', async () => {
    const harness: FlowHarness = createHarness()
    harness.scripted.script.openAuthorizationPage = async (): Promise<void> => {
      throw new DesktopBridgeError({ code: 'authorization_page_unavailable', message: 'No sign-in page is open for this attempt.' })
    }
    await openAndChoose({ harness, provider: 'anthropic' })
    await harness.flow.chooseMethod({ method: 'browser_authorization' })

    await harness.flow.openAuthorizationPage()

    expect(harness.flow.view()).toMatchObject({ kind: 'browser', failed: false, message: 'No sign-in page is open for this attempt.' })
  })
})

describe('ProviderSignInFlow.retry (113.a.2.8 §6)', () => {
  it('starts a new attempt with the same browser method after a failure', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'anthropic' })
    await harness.flow.chooseMethod({ method: 'browser_authorization' })
    harness.flow.receiveUpdate(updateOf({ attemptId: FIRST_ATTEMPT, stage: 'failed', failureCode: 'attempt_expired', message: 'Sign-in was not completed in time.' }))

    await harness.flow.retry()

    expect(harness.scripted.callsTo('startProviderSignIn').at(-1)?.input).toEqual({
      attemptId: SECOND_ATTEMPT,
      provider: 'anthropic',
      method: 'browser_authorization'
    })
    expect(harness.flow.view()).toMatchObject({ kind: 'browser', attemptId: SECOND_ATTEMPT, failed: false })
  })

  it('cancels a lingering attempt before it starts the new one', async () => {
    const harness: FlowHarness = createHarness()
    harness.scripted.script.submitAuthorizationResponse = async (): Promise<void> => {
      throw new DesktopBridgeError({ code: 'helper_unavailable', message: HELPER_STOPPED })
    }
    await openAndChoose({ harness, provider: 'anthropic' })
    await harness.flow.chooseMethod({ method: 'browser_authorization' })
    await harness.flow.submitAuthorizationResponse({ authorizationResponse: 'code' })

    await harness.flow.retry()

    expect(harness.scripted.callsTo('cancelProviderSignIn')).toEqual([
      { method: 'cancelProviderSignIn', input: { attemptId: FIRST_ATTEMPT } }
    ])
    expect(harness.scripted.callsTo('startProviderSignIn').at(-1)?.input).toMatchObject({ attemptId: SECOND_ATTEMPT })
  })
})

describe('ProviderSignInFlow.back and close (113.a.2.8 D5, A10)', () => {
  it('back cancels the active attempt and returns to the method step', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'anthropic' })
    await harness.flow.chooseMethod({ method: 'browser_authorization' })

    await harness.flow.back()

    expect(harness.scripted.callsTo('cancelProviderSignIn')).toEqual([
      { method: 'cancelProviderSignIn', input: { attemptId: FIRST_ATTEMPT } }
    ])
    expect(harness.flow.view()).toMatchObject({ kind: 'methods', provider: { provider: 'anthropic' } })
  })

  it('back from the API-key step of a provider with only an API key re-reads the provider list', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'kimi_for_coding' })

    await harness.flow.back()

    expect(harness.flow.view()).toEqual({ kind: 'providers', providers: ALL_PROVIDERS, errorMessage: null })
    expect(harness.scripted.callsTo('listProviderAuthentications')).toHaveLength(2)
  })

  it('back from a finished sign-in returns to a refreshed provider list', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'anthropic' })
    await harness.flow.chooseMethod({ method: 'browser_authorization' })
    harness.flow.receiveUpdate(updateOf({ attemptId: FIRST_ATTEMPT, stage: 'succeeded', subject: 'user@example.com', message: 'Signed in.' }))

    await harness.flow.back()

    expect(harness.flow.view()).toEqual({ kind: 'providers', providers: ALL_PROVIDERS, errorMessage: null })
    expect(harness.scripted.callsTo('listProviderAuthentications')).toHaveLength(2)
    expect(harness.scripted.callsTo('cancelProviderSignIn')).toHaveLength(0)
  })

  it('close cancels an active API-key verification and closes the dialog', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'openrouter' })
    await harness.flow.submitApiKey({ apiKey: 'sk-or-test' })

    await harness.flow.close()

    expect(harness.scripted.callsTo('cancelProviderSignIn')).toEqual([
      { method: 'cancelProviderSignIn', input: { attemptId: FIRST_ATTEMPT } }
    ])
    expect(harness.flow.view()).toEqual({ kind: 'closed' })
  })

  it('close with no active attempt closes the dialog and sends no cancel', async () => {
    const harness: FlowHarness = createHarness()
    await harness.flow.open()

    await harness.flow.close()

    expect(harness.flow.view()).toEqual({ kind: 'closed' })
    expect(harness.scripted.callsTo('cancelProviderSignIn')).toHaveLength(0)
  })

  it('open cancels an attempt the dialog still has running before it lists the providers again', async () => {
    const harness: FlowHarness = createHarness()
    await openAndChoose({ harness, provider: 'anthropic' })
    await harness.flow.chooseMethod({ method: 'browser_authorization' })

    await harness.flow.open()

    expect(harness.scripted.callsTo('cancelProviderSignIn')).toHaveLength(1)
    expect(harness.flow.view()).toEqual({ kind: 'providers', providers: ALL_PROVIDERS, errorMessage: null })
  })
})
