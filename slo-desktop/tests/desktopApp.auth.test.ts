// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ModelOption, ProviderAuthentication, ProviderSignInUpdate } from '../src/shared/contract'
import {
  buildProviderAuthentication,
  buildSidebarSession,
  composerTextarea,
  createScriptedBridge,
  mountDesktopApp,
  pressEnterWithDraft,
  type MountedDesktopApp,
  type ScriptedDesktopBridge
} from './fixtures/scriptedDesktopBridge'

/**
 * 113.a.2.8 A1, A2, A4, A13 through the whole desktop: Settings › Providers and `/auth` open one
 * dialog, the helper's updates reach it through the bridge subscription, and closing the window cancels
 * a running sign-in. `crypto.randomUUID` is pinned so the attempt id is known.
 */

const LIVE_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f81'
const ATTEMPT_ID: string = '5d1f0c2e-8a7b-4e3d-9c1a-2b3c4d5e6f01'
const KIMI_MODEL: ModelOption = {
  modelName: 'kimi-k2',
  displayName: 'Kimi K2',
  provider: 'kimi_for_coding',
  reasoningLevels: [],
  defaultReasoningLevel: 'off'
}
const KIMI_API_KEY: string = 'sk-kimi-integration-key'

let mounted: MountedDesktopApp | null = null

beforeEach(() => {
  vi.spyOn(globalThis.crypto, 'randomUUID').mockReturnValue(ATTEMPT_ID as `${string}-${string}-${string}-${string}-${string}`)
})

afterEach(() => {
  mounted?.dispose()
  mounted = null
  vi.restoreAllMocks()
})

async function mountWithSelectedSession({ providers }: { readonly providers: readonly ProviderAuthentication[] }): Promise<{
  readonly scripted: ScriptedDesktopBridge
  readonly root: HTMLElement
}> {
  const scripted: ScriptedDesktopBridge = createScriptedBridge({
    sessions: [buildSidebarSession({ sessionId: LIVE_ID, label: 'Refactor parser', availability: 'live' })],
    preferences: { selectedSessionId: LIVE_ID, sidebarWidthPx: 300 }
  })
  scripted.script.providerAuthentications = [...providers]
  mounted = mountDesktopApp({ bridge: scripted.bridge })
  await vi.waitFor(() => expect(composerTextarea(mounted!.root).disabled).toBe(false))
  return { scripted, root: mounted.root }
}

/** Opens Settings from the sidebar, shows its Providers section and asks it for the provider dialog. */
async function openProvidersFromSettings({ root }: { readonly root: HTMLElement }): Promise<void> {
  root.querySelector<HTMLButtonElement>('.side-foot button[data-control="settings"]')!.click()
  await vi.waitFor(() => expect(root.querySelector<HTMLElement>('.settings-view')?.hidden).toBe(false))
  root.querySelector<HTMLButtonElement>('button[data-settings-section="providers"]')!.click()
  const section: HTMLElement = root.querySelector<HTMLElement>('.settings-view section[aria-label="Providers"]')!
  await vi.waitFor(() => expect(section.hidden).toBe(false))
  section.querySelector<HTMLButtonElement>('button[data-providers-action="open"]')!.click()
}

function dialogOf(root: HTMLElement): HTMLElement {
  const dialog: HTMLElement | null = root.querySelector<HTMLElement>('[role="dialog"]')
  if (dialog === null) throw new Error('The provider dialog is not mounted')
  return dialog
}

function buttonIn({ element, action }: { readonly element: HTMLElement; readonly action: string }): HTMLButtonElement {
  const button: HTMLButtonElement | null = element.querySelector<HTMLButtonElement>(`button[data-action="${action}"]`)
  if (button === null) throw new Error(`No "${action}" button`)
  return button
}

function providerRowOf({ element, provider }: { readonly element: HTMLElement; readonly provider: string }): HTMLElement {
  const row: HTMLElement | null = element.querySelector<HTMLElement>(`[data-provider="${provider}"]`)
  if (row === null) throw new Error(`No row for ${provider}`)
  return row
}

function kimiUpdate(input: Pick<ProviderSignInUpdate, 'stage'> & Partial<ProviderSignInUpdate>): ProviderSignInUpdate {
  return {
    attemptId: ATTEMPT_ID,
    provider: 'kimi_for_coding',
    method: 'api_key',
    hasAuthorizationPage: false,
    redirectUri: null,
    userCode: null,
    verificationUri: null,
    expiresInSeconds: null,
    subject: null,
    message: null,
    failureCode: null,
    ...input
  }
}

describe('DesktopApp provider dialog (113.a.2.8 A1, A2)', () => {
  it('opens from Settings › Providers and lists each provider with its status line', async () => {
    const { scripted, root } = await mountWithSelectedSession({
      providers: [
        buildProviderAuthentication({ provider: 'anthropic', state: 'signed_in', source: 'store', authType: 'oauth', subject: 'user@example.com' }),
        buildProviderAuthentication({ provider: 'openai' })
      ]
    })

    await openProvidersFromSettings({ root })

    await vi.waitFor(() => expect(dialogOf(root).hidden).toBe(false))
    // The dialog opens on "Loading providers…"; the rows arrive with the helper's answer.
    await vi.waitFor(() => expect(providerRowOf({ element: dialogOf(root), provider: 'openai' })).toBeTruthy())
    expect(scripted.callsTo('listProviderAuthentications')).toHaveLength(1)
    expect(providerRowOf({ element: dialogOf(root), provider: 'anthropic' }).querySelector('.auth-provider__status')?.textContent).toBe(
      'Signed in as user@example.com'
    )
    expect(providerRowOf({ element: dialogOf(root), provider: 'openai' }).querySelector('.auth-provider__status')?.textContent).toBe('Not signed in')
  })

  it('/auth opens the same dialog and no longer points at a terminal command', async () => {
    const { scripted, root } = await mountWithSelectedSession({ providers: [buildProviderAuthentication({ provider: 'anthropic' })] })

    pressEnterWithDraft({ root, text: '/auth' })

    await vi.waitFor(() => expect(dialogOf(root).hidden).toBe(false))
    expect(scripted.callsTo('sendPrompt')).toHaveLength(0)
    expect(root.querySelector('.toast')?.textContent ?? '').not.toContain('slo auth')
  })

  it('a key saved in the dialog reaches the helper once, and the model menu lists the provider models without a restart (A4, A13)', async () => {
    const { scripted, root } = await mountWithSelectedSession({
      providers: [buildProviderAuthentication({ provider: 'kimi_for_coding' })]
    })
    scripted.script.models = []
    await openProvidersFromSettings({ root })
    await vi.waitFor(() => expect(providerRowOf({ element: dialogOf(root), provider: 'kimi_for_coding' })).toBeTruthy())

    buttonIn({ element: providerRowOf({ element: dialogOf(root), provider: 'kimi_for_coding' }), action: 'sign-in' }).click()
    const field: HTMLInputElement = dialogOf(root).querySelector<HTMLInputElement>('input[data-field="api-key"]')!
    field.value = KIMI_API_KEY
    buttonIn({ element: dialogOf(root), action: 'save-key' }).click()

    await vi.waitFor(() => expect(scripted.callsTo('startProviderSignIn')).toHaveLength(1))
    expect(scripted.callsTo('startProviderSignIn')[0].input).toEqual({
      attemptId: ATTEMPT_ID,
      provider: 'kimi_for_coding',
      method: 'api_key',
      apiKey: KIMI_API_KEY
    })
    scripted.script.providerAuthentications = [
      buildProviderAuthentication({ provider: 'kimi_for_coding', state: 'signed_in', source: 'store', authType: 'api_key' })
    ]
    scripted.script.models = [KIMI_MODEL]
    scripted.emitProviderSignInUpdate(kimiUpdate({ stage: 'succeeded', message: 'API key saved.' }))
    await vi.waitFor(() => expect(dialogOf(root).textContent).toContain('API key saved.'))

    buttonIn({ element: dialogOf(root), action: 'done' }).click()
    await vi.waitFor(() => expect(scripted.callsTo('listProviderAuthentications')).toHaveLength(2))
    buttonIn({ element: dialogOf(root), action: 'close' }).click()
    await vi.waitFor(() => expect(dialogOf(root).hidden).toBe(true))

    const modelChip: HTMLButtonElement = root.querySelector<HTMLButtonElement>('[data-chip="model"]')!
    await vi.waitFor(() => expect(modelChip.disabled).toBe(false))
    modelChip.click()
    await vi.waitFor(() => expect(root.querySelector('[data-model-name="kimi-k2"]')).not.toBeNull())
  })

  it('closing the window cancels a sign-in that is still running', async () => {
    const { scripted, root } = await mountWithSelectedSession({
      providers: [buildProviderAuthentication({ provider: 'anthropic' })]
    })
    await openProvidersFromSettings({ root })
    await vi.waitFor(() => expect(providerRowOf({ element: dialogOf(root), provider: 'anthropic' })).toBeTruthy())
    buttonIn({ element: providerRowOf({ element: dialogOf(root), provider: 'anthropic' }), action: 'sign-in' }).click()
    buttonIn({ element: dialogOf(root), action: 'choose-method' }).click()
    await vi.waitFor(() => expect(scripted.callsTo('startProviderSignIn')).toHaveLength(1))

    mounted!.dispose()
    mounted = null

    expect(scripted.callsTo('cancelProviderSignIn')).toEqual([{ method: 'cancelProviderSignIn', input: { attemptId: ATTEMPT_ID } }])
  })
})
