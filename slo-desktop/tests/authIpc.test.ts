import { afterEach, describe, expect, it, vi } from 'vitest'
import type { BrowserWindow, IpcMainInvokeEvent } from 'electron'
import type { SloHelperProcess } from '../src/main/helper/sloHelperProcess'
import type { AuthIpcHandle } from '../src/main/ipc/registerAuthIpc'
import {
  IpcChannel,
  type BridgeResult,
  type ProviderAuthentication,
  type ProviderSignInUpdate,
  type SloDesktopPreloadBridge
} from '../src/shared/contract'

/**
 * 113.a.2.8 §9.7: the sign-in channels cross preload -> IPC -> main -> helper. Electron and the helper
 * process are faked at their boundaries; the real contract schemas, preload envelope code, IPC handlers
 * and attempt registry run.
 */

type Handler = (event: IpcMainInvokeEvent, payload?: unknown) => Promise<BridgeResult<unknown>>
type RendererListener = (event: unknown, payload: unknown) => void

const ATTEMPT_ID = '5d1c7e02-9a4b-4c3d-8e6f-0a1b2c3d4e5f'
const API_KEY = 'sk-test-key-that-must-not-leak'
const AUTHORIZE_URL = 'https://auth.example.test/oauth/authorize?state=one-time-state'
const MAIN_FRAME = { routingId: 1, processId: 100 }

const electronFake = vi.hoisted(() => ({
  handlers: new Map<string, unknown>(),
  writtenTexts: [] as string[],
  openedUrls: [] as string[],
  invoke: vi.fn(),
  rendererListeners: new Map<string, unknown>(),
  exposed: {} as Record<string, unknown>
}))

vi.mock('electron', () => ({
  clipboard: { writeText: (text: string): void => void electronFake.writtenTexts.push(text) },
  shell: { openExternal: async (url: string): Promise<void> => void electronFake.openedUrls.push(url) },
  ipcMain: {
    handle: (channel: string, handler: unknown): void => void electronFake.handlers.set(channel, handler),
    removeHandler: (channel: string): void => void electronFake.handlers.delete(channel)
  },
  ipcRenderer: {
    invoke: electronFake.invoke,
    on: (channel: string, listener: unknown): void => void electronFake.rendererListeners.set(channel, listener),
    removeListener: (channel: string): void => void electronFake.rendererListeners.delete(channel)
  },
  contextBridge: { exposeInMainWorld: (name: string, api: unknown): void => void (electronFake.exposed[name] = api) }
}))

afterEach(() => {
  electronFake.handlers.clear()
  electronFake.writtenTexts.length = 0
  electronFake.openedUrls.length = 0
  electronFake.invoke.mockReset()
  electronFake.rendererListeners.clear()
  vi.restoreAllMocks()
})

interface HelperRequest {
  readonly operation: string
  readonly payload: unknown
}

interface AuthIpcHarness {
  readonly handle: AuthIpcHandle
  readonly event: IpcMainInvokeEvent
  readonly helperRequests: HelperRequest[]
  /** Messages main sent to the window, as `[channel, payload]`. */
  readonly sentToWindow: Array<readonly [string, unknown]>
  readonly handlerFor: (channel: string) => Handler
}

async function registerAuth({ providers = [] }: { readonly providers?: ProviderAuthentication[] } = {}): Promise<AuthIpcHarness> {
  const { registerAuthIpc } = await import('../src/main/ipc/registerAuthIpc')
  const helperRequests: HelperRequest[] = []
  const sentToWindow: Array<readonly [string, unknown]> = []
  const webContents = {
    mainFrame: MAIN_FRAME,
    on: vi.fn(),
    send: (channel: string, payload: unknown): void => void sentToWindow.push([channel, payload])
  }
  const window = { webContents, isDestroyed: (): boolean => false } as unknown as BrowserWindow
  const helper = {
    request: async (input: HelperRequest): Promise<unknown> => {
      helperRequests.push(input)
      return input.operation === 'list_provider_authentications' ? providers : null
    }
  } as unknown as SloHelperProcess
  const handle: AuthIpcHandle = registerAuthIpc({ window, helper: () => helper })
  const event = { sender: webContents, senderFrame: { ...MAIN_FRAME } } as unknown as IpcMainInvokeEvent
  return {
    handle,
    event,
    helperRequests,
    sentToWindow,
    handlerFor: (channel: string): Handler => electronFake.handlers.get(channel) as Handler
  }
}

function browserUpdate(): ProviderSignInUpdate {
  return {
    attemptId: ATTEMPT_ID,
    provider: 'anthropic',
    method: 'browser_authorization',
    stage: 'browser_authorization',
    hasAuthorizationPage: true,
    redirectUri: 'http://127.0.0.1:53692/callback',
    userCode: null,
    verificationUri: null,
    expiresInSeconds: null,
    subject: null,
    message: null,
    failureCode: null
  }
}

/** Starts a browser attempt through its handler and feeds the helper's first update in. */
async function startBrowserAttempt({ harness }: { readonly harness: AuthIpcHarness }): Promise<void> {
  await harness.handlerFor(IpcChannel.startProviderSignIn)(harness.event, {
    attemptId: ATTEMPT_ID,
    provider: 'anthropic',
    method: 'browser_authorization'
  })
  harness.handle.receiveUpdate({ update: browserUpdate(), authorizationPageUrl: AUTHORIZE_URL })
}

describe('registerAuthIpc handlers', () => {
  it('answers the provider rows the helper lists', async () => {
    const row: ProviderAuthentication = {
      provider: 'kimi_for_coding',
      displayName: 'Kimi For Coding',
      methods: ['api_key'],
      state: 'signed_out',
      source: null,
      authType: null,
      subject: null,
      expiresAt: null,
      notice: null
    }
    const harness: AuthIpcHarness = await registerAuth({ providers: [row] })

    const result = await harness.handlerFor(IpcChannel.listProviderAuthentications)(harness.event)

    expect(result).toEqual({ ok: true, value: [row] })
  })

  it('sends an API-key start to the helper once and answers with a success envelope', async () => {
    const harness: AuthIpcHarness = await registerAuth()
    const input = { attemptId: ATTEMPT_ID, provider: 'kimi_for_coding', method: 'api_key', apiKey: API_KEY }

    const result = await harness.handlerFor(IpcChannel.startProviderSignIn)(harness.event, input)

    expect(result).toEqual({ ok: true, value: null })
    expect(harness.helperRequests).toEqual([{ operation: 'start_provider_sign_in', payload: input }])
  })

  it.each([
    ['a blank key', { attemptId: ATTEMPT_ID, provider: 'kimi_for_coding', method: 'api_key', apiKey: '   ' }],
    ['a key on a browser start', { attemptId: ATTEMPT_ID, provider: 'anthropic', method: 'browser_authorization', apiKey: API_KEY }],
    ['an unknown provider', { attemptId: ATTEMPT_ID, provider: 'someone-else', method: 'api_key', apiKey: API_KEY }],
    ['an attempt id that is not a UUID', { attemptId: 'one', provider: 'anthropic', method: 'browser_authorization' }]
  ])('refuses a start with %s as invalid_request, without the key in the answer, and sends nothing', async (_name, input) => {
    const harness: AuthIpcHarness = await registerAuth()

    const result = await harness.handlerFor(IpcChannel.startProviderSignIn)(harness.event, input)

    expect(result).toMatchObject({ ok: false, error: { code: 'invalid_request' } })
    expect(JSON.stringify(result)).not.toContain(API_KEY)
    expect(harness.helperRequests).toEqual([])
  })

  it('refuses every channel from another frame with invalid_sender and sends nothing', async () => {
    const harness: AuthIpcHarness = await registerAuth()
    const foreignEvent = { ...harness.event, senderFrame: { routingId: 9, processId: 9 } } as unknown as IpcMainInvokeEvent
    const channels: string[] = [
      IpcChannel.listProviderAuthentications,
      IpcChannel.startProviderSignIn,
      IpcChannel.submitAuthorizationResponse,
      IpcChannel.cancelProviderSignIn,
      IpcChannel.openAuthorizationPage,
      IpcChannel.copyAuthorizationLink
    ]

    const results = await Promise.all(
      channels.map((channel: string) => harness.handlerFor(channel)(foreignEvent, { attemptId: ATTEMPT_ID }))
    )

    results.forEach((result) => expect(result).toMatchObject({ ok: false, error: { code: 'invalid_sender' } }))
    expect(harness.helperRequests).toEqual([])
    expect(electronFake.writtenTexts).toEqual([])
    expect(electronFake.openedUrls).toEqual([])
  })

  it('forwards a pasted response and a cancel to the helper', async () => {
    const harness: AuthIpcHarness = await registerAuth()
    const response = { attemptId: ATTEMPT_ID, authorizationResponse: 'code#state' }

    const submitted = await harness.handlerFor(IpcChannel.submitAuthorizationResponse)(harness.event, response)
    const cancelled = await harness.handlerFor(IpcChannel.cancelProviderSignIn)(harness.event, { attemptId: ATTEMPT_ID })

    expect([submitted, cancelled]).toEqual([
      { ok: true, value: null },
      { ok: true, value: null }
    ])
    expect(harness.helperRequests).toEqual([
      { operation: 'submit_authorization_response', payload: response },
      { operation: 'cancel_provider_sign_in', payload: { attemptId: ATTEMPT_ID } }
    ])
  })

  it('refuses an empty pasted response as invalid_request', async () => {
    const harness: AuthIpcHarness = await registerAuth()

    const result = await harness.handlerFor(IpcChannel.submitAuthorizationResponse)(harness.event, {
      attemptId: ATTEMPT_ID,
      authorizationResponse: ''
    })

    expect(result).toMatchObject({ ok: false, error: { code: 'invalid_request' } })
    expect(harness.helperRequests).toEqual([])
  })

  it('opens the authorize page in the shell once and sends the window the update without the URL', async () => {
    const harness: AuthIpcHarness = await registerAuth()

    await startBrowserAttempt({ harness })

    expect(electronFake.openedUrls).toEqual([AUTHORIZE_URL])
    expect(harness.sentToWindow).toEqual([[IpcChannel.providerSignInUpdate, browserUpdate()]])
    expect(JSON.stringify(harness.sentToWindow)).not.toContain('one-time-state')
  })

  it('opens and copies the held page for the attempt id alone', async () => {
    const harness: AuthIpcHarness = await registerAuth()
    await startBrowserAttempt({ harness })

    const opened = await harness.handlerFor(IpcChannel.openAuthorizationPage)(harness.event, { attemptId: ATTEMPT_ID })
    const copied = await harness.handlerFor(IpcChannel.copyAuthorizationLink)(harness.event, { attemptId: ATTEMPT_ID })

    expect([opened, copied]).toEqual([
      { ok: true, value: null },
      { ok: true, value: null }
    ])
    expect(electronFake.openedUrls).toEqual([AUTHORIZE_URL, AUTHORIZE_URL])
    expect(electronFake.writtenTexts).toEqual([AUTHORIZE_URL])
  })

  it('answers authorization_page_unavailable when no attempt holds a page', async () => {
    const harness: AuthIpcHarness = await registerAuth()

    const opened = await harness.handlerFor(IpcChannel.openAuthorizationPage)(harness.event, { attemptId: ATTEMPT_ID })
    const copied = await harness.handlerFor(IpcChannel.copyAuthorizationLink)(harness.event, { attemptId: ATTEMPT_ID })

    expect(opened).toMatchObject({ ok: false, error: { code: 'authorization_page_unavailable' } })
    expect(copied).toMatchObject({ ok: false, error: { code: 'authorization_page_unavailable' } })
    expect(electronFake.writtenTexts).toEqual([])
  })

  it('removes the six handlers and cancels the active attempt when the window is disposed', async () => {
    const harness: AuthIpcHarness = await registerAuth()
    await startBrowserAttempt({ harness })

    harness.handle.dispose()

    expect([...electronFake.handlers.keys()]).toEqual([])
    expect(harness.helperRequests.at(-1)).toEqual({ operation: 'cancel_provider_sign_in', payload: { attemptId: ATTEMPT_ID } })
  })
})

describe('preload sign-in entries', () => {
  async function preloadBridge(): Promise<SloDesktopPreloadBridge> {
    await import('../src/preload/index')
    return electronFake.exposed.sloDesktop as SloDesktopPreloadBridge
  }

  it('invokes each sign-in channel with its input and resolves to an undefined-valued envelope', async () => {
    const bridge: SloDesktopPreloadBridge = await preloadBridge()
    electronFake.invoke.mockResolvedValue({ ok: true, value: null })
    const start = { attemptId: ATTEMPT_ID, provider: 'kimi_for_coding', method: 'api_key', apiKey: API_KEY } as const
    const response = { attemptId: ATTEMPT_ID, authorizationResponse: 'code#state' }
    const reference = { attemptId: ATTEMPT_ID }

    const results = [
      await bridge.startProviderSignIn(start),
      await bridge.submitAuthorizationResponse(response),
      await bridge.cancelProviderSignIn(reference),
      await bridge.openAuthorizationPage(reference),
      await bridge.copyAuthorizationLink(reference)
    ]

    results.forEach((result) => expect(result).toEqual({ ok: true, value: undefined }))
    expect(electronFake.invoke.mock.calls).toEqual([
      [IpcChannel.startProviderSignIn, start],
      [IpcChannel.submitAuthorizationResponse, response],
      [IpcChannel.cancelProviderSignIn, reference],
      [IpcChannel.openAuthorizationPage, reference],
      [IpcChannel.copyAuthorizationLink, reference]
    ])
  })

  it('passes a failure envelope through with its code', async () => {
    const bridge: SloDesktopPreloadBridge = await preloadBridge()
    const failure = { ok: false, error: { code: 'sign_in_in_progress', message: 'Another sign-in is in progress. Cancel it first.' } }
    electronFake.invoke.mockResolvedValue(failure)

    const result = await bridge.startProviderSignIn({ attemptId: ATTEMPT_ID, provider: 'anthropic', method: 'browser_authorization' })

    expect(result).toEqual(failure)
  })

  it('answers a malformed provider list as internal_error', async () => {
    const bridge: SloDesktopPreloadBridge = await preloadBridge()
    electronFake.invoke.mockResolvedValue({ ok: true, value: [{ provider: 'anthropic' }] })

    const result = await bridge.listProviderAuthentications()

    expect(electronFake.invoke).toHaveBeenCalledWith(IpcChannel.listProviderAuthentications, undefined)
    expect(result).toMatchObject({ ok: false, error: { code: 'internal_error' } })
  })

  it('delivers a sign-in update without any field the contract does not name, and drops a malformed one', async () => {
    const bridge: SloDesktopPreloadBridge = await preloadBridge()
    const received: ProviderSignInUpdate[] = []
    const unsubscribe: () => void = bridge.onProviderSignInUpdate((update: ProviderSignInUpdate): void => void received.push(update))
    const deliver = electronFake.rendererListeners.get(IpcChannel.providerSignInUpdate) as RendererListener

    deliver({}, { ...browserUpdate(), authorizationPageUrl: AUTHORIZE_URL })
    deliver({}, { attemptId: ATTEMPT_ID, stage: 'succeeded' })
    unsubscribe()

    expect(received).toEqual([browserUpdate()])
    expect(electronFake.rendererListeners.has(IpcChannel.providerSignInUpdate)).toBe(false)
  })
})
