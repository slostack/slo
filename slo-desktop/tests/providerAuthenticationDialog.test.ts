// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ProviderAuthenticationDialog } from '../src/renderer/src/auth/providerAuthenticationDialog'
import { ProviderSignInFlow, type ProviderSignInView } from '../src/renderer/src/auth/providerSignInFlow'
import {
  DesktopBridgeError,
  type ProviderAuthentication,
  type ProviderId,
  type ProviderSignInUpdate,
  type SignInMethod
} from '../src/shared/contract'
import { buildProviderAuthentication, createScriptedBridge, type ScriptedDesktopBridge } from './fixtures/scriptedDesktopBridge'

/**
 * 113.a.2.8 §3, §4, §9.8 and A1–A12 (renderer): the dialog renders the flow's views and calls the flow;
 * it never calls the bridge. Each test drives the real flow over the scripted bridge.
 */

const ATTEMPT_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f01'
const ALL_PROVIDERS: readonly ProviderAuthentication[] = [
  buildProviderAuthentication({ provider: 'anthropic' }),
  buildProviderAuthentication({ provider: 'openai' }),
  buildProviderAuthentication({ provider: 'kimi_for_coding' }),
  buildProviderAuthentication({ provider: 'openrouter' })
]
const CALLBACK_NOTICE: string = 'Slo did not receive the browser callback. Paste the code or the final redirect URL to finish.'

interface DialogHarness {
  readonly dialog: ProviderAuthenticationDialog
  readonly flow: ProviderSignInFlow
  readonly scripted: ScriptedDesktopBridge
  readonly element: HTMLElement
}

const mountedElements: HTMLElement[] = []

function mountDialog({ providers = ALL_PROVIDERS }: { readonly providers?: readonly ProviderAuthentication[] } = {}): DialogHarness {
  const scripted: ScriptedDesktopBridge = createScriptedBridge({ sessions: [] })
  scripted.script.providerAuthentications = [...providers]
  let dialog: ProviderAuthenticationDialog | null = null
  const flow: ProviderSignInFlow = new ProviderSignInFlow({
    bridge: scripted.bridge,
    onChange: (view: ProviderSignInView): void => dialog?.render(view),
    createAttemptId: (): string => ATTEMPT_ID
  })
  dialog = new ProviderAuthenticationDialog({ flow })
  document.body.append(dialog.element)
  mountedElements.push(dialog.element)
  return { dialog, flow, scripted, element: dialog.element }
}

afterEach(() => {
  for (const element of mountedElements.splice(0)) element.remove()
})

function buttonNamed({ element, label }: { readonly element: HTMLElement; readonly label: string }): HTMLButtonElement {
  const button: HTMLButtonElement | undefined = [...element.querySelectorAll<HTMLButtonElement>('button')].find(
    (candidate: HTMLButtonElement): boolean => candidate.textContent === label
  )
  if (button === undefined) throw new Error(`No button labelled "${label}"`)
  return button
}

function inputFor({ element, field }: { readonly element: HTMLElement; readonly field: string }): HTMLInputElement {
  const input: HTMLInputElement | null = element.querySelector<HTMLInputElement>(`input[data-field="${field}"]`)
  if (input === null) throw new Error(`No input for "${field}"`)
  return input
}

function methodLabels({ element }: { readonly element: HTMLElement }): string[] {
  return [...element.querySelectorAll<HTMLButtonElement>('button[data-action="choose-method"]')].map(
    (button: HTMLButtonElement): string => button.textContent ?? ''
  )
}

function rowFor({ element, provider }: { readonly element: HTMLElement; readonly provider: ProviderId }): HTMLElement {
  const row: HTMLElement | null = element.querySelector<HTMLElement>(`[data-provider="${provider}"]`)
  if (row === null) throw new Error(`No row for ${provider}`)
  return row
}

function updateOf(input: {
  readonly stage: ProviderSignInUpdate['stage']
  readonly method?: SignInMethod
  readonly provider?: ProviderId
  readonly hasAuthorizationPage?: boolean
  readonly redirectUri?: string | null
  readonly userCode?: string | null
  readonly verificationUri?: string | null
  readonly expiresInSeconds?: number | null
  readonly subject?: string | null
  readonly message?: string | null
  readonly failureCode?: ProviderSignInUpdate['failureCode']
}): ProviderSignInUpdate {
  return {
    attemptId: ATTEMPT_ID,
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

/** Opens the dialog, picks a provider and one of its page methods. The attempt is then waiting for its first update. */
async function startPageAttempt({ harness, provider, method }: { readonly harness: DialogHarness; readonly provider: ProviderId; readonly method: SignInMethod }): Promise<void> {
  await harness.flow.open()
  harness.flow.chooseProvider({ provider })
  await harness.flow.chooseMethod({ method })
}

describe('ProviderAuthenticationDialog overlay (113.a.2.8 §9.8, A1)', () => {
  it('is a modal dialog labelled by its title and stays hidden while closed', () => {
    const { element } = mountDialog()

    expect(element.getAttribute('role')).toBe('dialog')
    expect(element.getAttribute('aria-modal')).toBe('true')
    const titleId: string | null = element.getAttribute('aria-labelledby')
    expect(titleId).not.toBeNull()
    expect(element.querySelector(`#${titleId}`)?.textContent).toBe('Providers')
    expect(element.hidden).toBe(true)
  })

  it('opens on the provider list when the flow opens', async () => {
    const { flow, element } = mountDialog()

    await flow.open()

    expect(element.hidden).toBe(false)
    expect(element.querySelectorAll('[data-provider]')).toHaveLength(4)
  })

  it('cancels an active sign-in with its attempt id and closes on Escape', async () => {
    const harness: DialogHarness = mountDialog()
    await startPageAttempt({ harness, provider: 'anthropic', method: 'browser_authorization' })

    harness.element.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))

    await vi.waitFor(() => expect(harness.element.hidden).toBe(true))
    expect(harness.scripted.callsTo('cancelProviderSignIn')).toEqual([{ method: 'cancelProviderSignIn', input: { attemptId: ATTEMPT_ID } }])
  })

  it('closes on Escape from the provider list', async () => {
    const harness: DialogHarness = mountDialog()
    await harness.flow.open()

    harness.element.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))

    await vi.waitFor(() => expect(harness.element.hidden).toBe(true))
    expect(harness.scripted.callsTo('cancelProviderSignIn')).toHaveLength(0)
  })
})

describe('provider list status lines (113.a.2.8 §4.1, A2)', () => {
  it.each([
    {
      name: 'a stored OAuth sign-in shows the subject',
      provider: buildProviderAuthentication({ provider: 'openai', state: 'signed_in', source: 'store', authType: 'oauth', subject: 'user@example.com' }),
      line: 'Signed in as user@example.com'
    },
    {
      name: 'a stored OAuth sign-in without a subject says only that it is signed in',
      provider: buildProviderAuthentication({ provider: 'openai', state: 'signed_in', source: 'store', authType: 'oauth' }),
      line: 'Signed in'
    },
    {
      name: 'a stored API key says it is signed in with an API key',
      provider: buildProviderAuthentication({ provider: 'kimi_for_coding', state: 'signed_in', source: 'store', authType: 'api_key' }),
      line: 'Signed in with an API key'
    },
    {
      name: 'an environment variable says a saved credential is used only when it is unset',
      provider: buildProviderAuthentication({ provider: 'kimi_for_coding', state: 'signed_in', source: 'environment', authType: 'api_key' }),
      line: 'Signed in from an environment variable. A saved credential is used only when it is unset.'
    },
    {
      name: 'the legacy Claude Code file says so',
      provider: buildProviderAuthentication({ provider: 'anthropic', state: 'signed_in', source: 'legacy', authType: 'oauth' }),
      line: 'Signed in from Claude Code credentials'
    },
    {
      name: 'an expired row asks for a new sign-in',
      provider: buildProviderAuthentication({ provider: 'anthropic', state: 'expired' }),
      line: 'Sign-in expired. Sign in again.'
    },
    {
      name: 'no credential says not signed in',
      provider: buildProviderAuthentication({ provider: 'anthropic', state: 'signed_out' }),
      line: 'Not signed in'
    }
  ])('$name', async ({ provider, line }) => {
    const harness: DialogHarness = mountDialog({ providers: [provider] })

    await harness.flow.open()

    expect(rowFor({ element: harness.element, provider: provider.provider }).querySelector('.auth-provider__status')?.textContent).toBe(line)
  })

  it('shows the notice of a blank OpenRouter environment variable under its row', async () => {
    const notice: string = 'SLO_OPENROUTER_API_KEY is set but blank. Unset it or set a key.'
    const harness: DialogHarness = mountDialog({
      providers: [buildProviderAuthentication({ provider: 'openrouter', notice })]
    })

    await harness.flow.open()

    expect(rowFor({ element: harness.element, provider: 'openrouter' }).querySelector('.auth-provider__notice')?.textContent).toBe(notice)
  })

  it('lists the four providers by display name, in the helper order', async () => {
    const harness: DialogHarness = mountDialog()

    await harness.flow.open()

    const names: string[] = [...harness.element.querySelectorAll('.auth-provider__name')].map((name: Element): string => name.textContent ?? '')
    expect(names).toEqual(['Anthropic (Claude / Claude Code)', 'OpenAI (ChatGPT)', 'Kimi For Coding', 'OpenRouter'])
  })
})

describe('method and API-key steps (113.a.2.8 §4.2, §4.3, A3, A4, A5)', () => {
  it('offers Browser authorization then Paste an API key for Anthropic', async () => {
    const harness: DialogHarness = mountDialog()
    await harness.flow.open()

    harness.flow.chooseProvider({ provider: 'anthropic' })

    expect(methodLabels({ element: harness.element })).toEqual(['Browser authorization', 'Paste an API key'])
  })

  it('offers Browser authorization, Device authorization, then Paste an API key for OpenAI', async () => {
    const harness: DialogHarness = mountDialog()
    await harness.flow.open()

    harness.flow.chooseProvider({ provider: 'openai' })

    expect(methodLabels({ element: harness.element })).toEqual(['Browser authorization', 'Device authorization', 'Paste an API key'])
  })

  it('shows the key field straight away for Kimi For Coding, with no method step', async () => {
    const harness: DialogHarness = mountDialog()
    await harness.flow.open()

    harness.flow.chooseProvider({ provider: 'kimi_for_coding' })

    expect(inputFor({ element: harness.element, field: 'api-key' }).type).toBe('password')
    expect(methodLabels({ element: harness.element })).toEqual([])
  })

  it('gives the key field no autofill and no spell check', async () => {
    const harness: DialogHarness = mountDialog()
    await harness.flow.open()
    harness.flow.chooseProvider({ provider: 'kimi_for_coding' })

    const input: HTMLInputElement = inputFor({ element: harness.element, field: 'api-key' })

    expect(input.getAttribute('autocomplete')).toBe('off')
    expect(input.getAttribute('spellcheck')).toBe('false')
  })

  it('clears the key field before the helper receives the key', async () => {
    const harness: DialogHarness = mountDialog()
    await harness.flow.open()
    harness.flow.chooseProvider({ provider: 'kimi_for_coding' })
    // The flow re-renders the step before it calls the bridge, so the field the user typed in is held here
    // and read during the call: a fresh query would show the rebuilt, empty field either way.
    const typedField: HTMLInputElement = inputFor({ element: harness.element, field: 'api-key' })
    let typedValueAtCall: string | null = null
    harness.scripted.script.startProviderSignIn = async (): Promise<void> => {
      typedValueAtCall = typedField.value
    }
    typedField.value = 'sk-kimi-test-key'

    buttonNamed({ element: harness.element, label: 'Save key' }).click()

    await vi.waitFor(() => expect(harness.scripted.callsTo('startProviderSignIn')).toHaveLength(1))
    expect(typedValueAtCall).toBe('')
    expect(harness.scripted.callsTo('startProviderSignIn')[0].input).toMatchObject({ apiKey: 'sk-kimi-test-key' })
  })

  it('shows the required message for a blank key and sends nothing', async () => {
    const harness: DialogHarness = mountDialog()
    await harness.flow.open()
    harness.flow.chooseProvider({ provider: 'kimi_for_coding' })

    buttonNamed({ element: harness.element, label: 'Save key' }).click()

    await vi.waitFor(() => expect(harness.element.querySelector('[role="alert"]')?.textContent).toBe('API key is required.'))
    expect(harness.scripted.callsTo('startProviderSignIn')).toHaveLength(0)
  })

  it('keeps the typed key out of the page and out of the flow view', async () => {
    const apiKey: string = 'sk-kimi-never-rendered-12345'
    const harness: DialogHarness = mountDialog()
    await harness.flow.open()
    harness.flow.chooseProvider({ provider: 'kimi_for_coding' })
    inputFor({ element: harness.element, field: 'api-key' }).value = apiKey

    buttonNamed({ element: harness.element, label: 'Save key' }).click()

    await vi.waitFor(() => expect(harness.scripted.callsTo('startProviderSignIn')).toHaveLength(1))
    expect(harness.element.innerHTML).not.toContain(apiKey)
    expect(JSON.stringify(harness.flow.view())).not.toContain(apiKey)
  })
})

describe('browser step (113.a.2.8 §4.4, A6, A7)', () => {
  it('shows Open again and Copy link only once main holds the page, and no URL in the page', async () => {
    const harness: DialogHarness = mountDialog()
    await startPageAttempt({ harness, provider: 'anthropic', method: 'browser_authorization' })
    expect(buttonNamed({ element: harness.element, label: 'Open again' }).disabled).toBe(true)

    harness.flow.receiveUpdate(
      updateOf({ stage: 'browser_authorization', hasAuthorizationPage: true, redirectUri: 'http://127.0.0.1:53692/callback' })
    )

    expect(buttonNamed({ element: harness.element, label: 'Open again' }).disabled).toBe(false)
    expect(buttonNamed({ element: harness.element, label: 'Copy link' }).disabled).toBe(false)
    expect(harness.element.querySelector('a[href]')).toBeNull()
    expect(harness.element.textContent).not.toContain('https://')
    expect(harness.element.textContent).toContain('http://127.0.0.1:53692/callback')
  })

  it('asks main to open the page and copy the link for the attempt, never sending a URL', async () => {
    const harness: DialogHarness = mountDialog()
    await startPageAttempt({ harness, provider: 'anthropic', method: 'browser_authorization' })
    harness.flow.receiveUpdate(updateOf({ stage: 'browser_authorization', hasAuthorizationPage: true, redirectUri: 'http://127.0.0.1:53692/callback' }))

    buttonNamed({ element: harness.element, label: 'Open again' }).click()
    buttonNamed({ element: harness.element, label: 'Copy link' }).click()

    await vi.waitFor(() => expect(harness.scripted.callsTo('copyAuthorizationLink')).toHaveLength(1))
    expect(harness.scripted.callsTo('openAuthorizationPage')).toEqual([{ method: 'openAuthorizationPage', input: { attemptId: ATTEMPT_ID } }])
    expect(harness.scripted.callsTo('copyAuthorizationLink')).toEqual([{ method: 'copyAuthorizationLink', input: { attemptId: ATTEMPT_ID } }])
  })

  it('shows the callback notice and keeps the paste box enabled', async () => {
    const harness: DialogHarness = mountDialog()
    await startPageAttempt({ harness, provider: 'anthropic', method: 'browser_authorization' })

    harness.flow.receiveUpdate(updateOf({ stage: 'callback_unavailable' }))

    expect(harness.element.textContent).toContain(CALLBACK_NOTICE)
    expect(inputFor({ element: harness.element, field: 'authorization-response' }).disabled).toBe(false)
  })

  it('sends a pasted response, clears the field before the call, and then disables the paste box', async () => {
    const harness: DialogHarness = mountDialog()
    await startPageAttempt({ harness, provider: 'anthropic', method: 'browser_authorization' })
    // Held by reference for the same reason as the key field: the flow re-renders before it calls the bridge.
    const typedField: HTMLInputElement = inputFor({ element: harness.element, field: 'authorization-response' })
    let typedValueAtCall: string | null = null
    harness.scripted.script.submitAuthorizationResponse = async (): Promise<void> => {
      typedValueAtCall = typedField.value
    }
    typedField.value = 'auth-code#state-value'

    buttonNamed({ element: harness.element, label: 'Submit response' }).click()

    await vi.waitFor(() => expect(harness.scripted.callsTo('submitAuthorizationResponse')).toHaveLength(1))
    expect(typedValueAtCall).toBe('')
    expect(harness.scripted.callsTo('submitAuthorizationResponse')[0].input).toEqual({
      attemptId: ATTEMPT_ID,
      authorizationResponse: 'auth-code#state-value'
    })
    expect(harness.element.textContent).toContain('Response submitted; waiting for the provider…')
    expect(inputFor({ element: harness.element, field: 'authorization-response' }).disabled).toBe(true)
  })

  it('shows a failure as the update message in an alert, with Try again', async () => {
    const harness: DialogHarness = mountDialog()
    await startPageAttempt({ harness, provider: 'anthropic', method: 'browser_authorization' })

    harness.flow.receiveUpdate(
      updateOf({ stage: 'failed', failureCode: 'attempt_expired', message: 'Sign-in was not completed in time. Use Back to start a new attempt.' })
    )

    expect(harness.element.querySelector('[role="alert"]')?.textContent).toBe('Sign-in was not completed in time. Use Back to start a new attempt.')
    expect(buttonNamed({ element: harness.element, label: 'Try again' })).toBeTruthy()
  })

  it('shows the helper_unavailable message when the helper refuses to start the attempt', async () => {
    const harness: DialogHarness = mountDialog()
    harness.scripted.script.startProviderSignIn = async (): Promise<void> => {
      throw new DesktopBridgeError({ code: 'helper_unavailable', message: 'The Slo helper stopped. Start sign-in again.' })
    }
    await harness.flow.open()
    harness.flow.chooseProvider({ provider: 'anthropic' })

    await harness.flow.chooseMethod({ method: 'browser_authorization' })

    expect(harness.element.querySelector('[role="alert"]')?.textContent).toBe('The Slo helper stopped. Start sign-in again.')
  })

  it('Back cancels the attempt and returns to the method choice', async () => {
    const harness: DialogHarness = mountDialog()
    await startPageAttempt({ harness, provider: 'anthropic', method: 'browser_authorization' })

    buttonNamed({ element: harness.element, label: 'Back' }).click()

    await vi.waitFor(() => expect(methodLabels({ element: harness.element })).toEqual(['Browser authorization', 'Paste an API key']))
    expect(harness.scripted.callsTo('cancelProviderSignIn')).toEqual([{ method: 'cancelProviderSignIn', input: { attemptId: ATTEMPT_ID } }])
  })

  it('Close cancels the attempt and hides the dialog', async () => {
    const harness: DialogHarness = mountDialog()
    await startPageAttempt({ harness, provider: 'anthropic', method: 'browser_authorization' })

    buttonNamed({ element: harness.element, label: 'Close' }).click()

    await vi.waitFor(() => expect(harness.element.hidden).toBe(true))
    expect(harness.scripted.callsTo('cancelProviderSignIn')).toEqual([{ method: 'cancelProviderSignIn', input: { attemptId: ATTEMPT_ID } }])
  })
})

describe('device step (113.a.2.8 §4.5, A8)', () => {
  async function deviceStep(): Promise<DialogHarness> {
    const harness: DialogHarness = mountDialog()
    await startPageAttempt({ harness, provider: 'openai', method: 'device_authorization' })
    harness.flow.receiveUpdate(
      updateOf({
        stage: 'device_authorization',
        method: 'device_authorization',
        provider: 'openai',
        userCode: 'ABCD-1234',
        verificationUri: 'https://auth.openai.com/codex/device',
        expiresInSeconds: 901
      })
    )
    return harness
  }

  it('shows the user code, the page, and the expiry rounded up to whole minutes', async () => {
    const harness: DialogHarness = await deviceStep()

    expect(harness.element.querySelector('code')?.textContent).toBe('ABCD-1234')
    expect(harness.element.textContent).toContain('https://auth.openai.com/codex/device')
    expect(harness.element.textContent).toContain('Code expires in 16 minutes')
    expect(harness.element.querySelector('a[href]')).toBeNull()
  })

  it('Copy code copies the code through copyText', async () => {
    const harness: DialogHarness = await deviceStep()

    buttonNamed({ element: harness.element, label: 'Copy code' }).click()

    await vi.waitFor(() => expect(harness.scripted.callsTo('copyText')).toHaveLength(1))
    expect(harness.scripted.callsTo('copyText')[0].input).toEqual({ text: 'ABCD-1234' })
  })

  it('Open page asks main to open the page of the attempt', async () => {
    const harness: DialogHarness = await deviceStep()

    buttonNamed({ element: harness.element, label: 'Open page' }).click()

    await vi.waitFor(() => expect(harness.scripted.callsTo('openAuthorizationPage')).toHaveLength(1))
    expect(harness.scripted.callsTo('openAuthorizationPage')[0].input).toEqual({ attemptId: ATTEMPT_ID })
  })
})

describe('success, focus and re-render (113.a.2.8 D5, §9.8)', () => {
  it('Done returns to a refreshed provider list', async () => {
    const harness: DialogHarness = mountDialog()
    await startPageAttempt({ harness, provider: 'anthropic', method: 'browser_authorization' })
    harness.flow.receiveUpdate(updateOf({ stage: 'succeeded', subject: 'user@example.com', message: 'Signed in.' }))
    expect(harness.element.textContent).toContain('Signed in.')

    buttonNamed({ element: harness.element, label: 'Done' }).click()

    await vi.waitFor(() => expect(harness.element.querySelectorAll('[data-provider]')).toHaveLength(4))
    expect(harness.scripted.callsTo('listProviderAuthentications')).toHaveLength(2)
  })

  it('moves focus to the first control of each new step', async () => {
    const harness: DialogHarness = mountDialog()
    await harness.flow.open()

    harness.flow.chooseProvider({ provider: 'anthropic' })

    expect(document.activeElement).toBe(buttonNamed({ element: harness.element, label: 'Browser authorization' }))
  })

  it('keeps the text in the paste box when an update rebuilds the same step', async () => {
    const harness: DialogHarness = mountDialog()
    await startPageAttempt({ harness, provider: 'anthropic', method: 'browser_authorization' })
    harness.flow.receiveUpdate(updateOf({ stage: 'browser_authorization', hasAuthorizationPage: true }))
    const typedInto: HTMLInputElement = inputFor({ element: harness.element, field: 'authorization-response' })
    typedInto.value = 'pasted-code'
    typedInto.focus()

    harness.flow.receiveUpdate(updateOf({ stage: 'callback_unavailable' }))

    const rebuilt: HTMLInputElement = inputFor({ element: harness.element, field: 'authorization-response' })
    expect(rebuilt).not.toBe(typedInto)
    expect(rebuilt.value).toBe('pasted-code')
    expect(document.activeElement).toBe(rebuilt)
    expect(JSON.stringify(harness.flow.view())).not.toContain('pasted-code')
  })

  it('drops the typed key when the user leaves the step and comes back', async () => {
    const harness: DialogHarness = mountDialog()
    await harness.flow.open()
    harness.flow.chooseProvider({ provider: 'anthropic' })
    await harness.flow.chooseMethod({ method: 'api_key' })
    inputFor({ element: harness.element, field: 'api-key' }).value = 'sk-partly-typed'

    await harness.flow.back()
    await harness.flow.chooseMethod({ method: 'api_key' })

    expect(inputFor({ element: harness.element, field: 'api-key' }).value).toBe('')
  })

  it('keeps Tab inside the dialog: it wraps from the last control to the first and back', async () => {
    const harness: DialogHarness = mountDialog()
    await harness.flow.open()
    harness.flow.chooseProvider({ provider: 'anthropic' })
    const first: HTMLButtonElement = buttonNamed({ element: harness.element, label: 'Browser authorization' })
    const last: HTMLButtonElement = buttonNamed({ element: harness.element, label: 'Close' })

    last.focus()
    last.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true }))
    expect(document.activeElement).toBe(first)

    first.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, bubbles: true, cancelable: true }))
    expect(document.activeElement).toBe(last)
  })
})
