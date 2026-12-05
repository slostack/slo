import { describe, expect, it, vi } from 'vitest'
import { createDesktopBridge, unwrapBridgeResult } from '../src/renderer/src/app/desktopBridge'
import { createUnavailableBridge } from '../src/renderer/src/app/unavailableBridge'
import {
  DesktopBridgeError,
  type AddRemoteNodeInput,
  type BridgeResult,
  type DesktopErrorCode,
  type NodeView,
  type ProviderAuthentication,
  type SloDesktopBridge,
  type SloDesktopPreloadBridge
} from '../src/shared/contract'

describe('unwrapBridgeResult', () => {
  it('returns the value of a success envelope', async () => {
    const result: Promise<BridgeResult<number>> = Promise.resolve({ ok: true, value: 7 })
    await expect(unwrapBridgeResult({ result })).resolves.toBe(7)
  })

  it('throws DesktopBridgeError carrying the code of a failure envelope', async () => {
    // A structured-clone round trip models what contextBridge does to the envelope: plain data survives.
    const envelope: BridgeResult<number> = structuredClone({
      ok: false,
      error: { code: 'session_unavailable', message: 'Session is not running' }
    })
    const failure: unknown = await unwrapBridgeResult({ result: Promise.resolve(envelope) }).catch((error: unknown) => error)
    expect(failure).toBeInstanceOf(DesktopBridgeError)
    expect((failure as DesktopBridgeError).code).toBe('session_unavailable')
  })
})

/** 113.a.2.5 A15: a settings refusal crosses the preload as data and keeps its code. */
describe('createDesktopBridge settings methods', () => {
  it('throws DesktopBridgeError with the model_unavailable code when requestSessionSettings fails', async () => {
    const failure: BridgeResult<never> = structuredClone({
      ok: false as const,
      error: { code: 'model_unavailable' as const, message: 'That model is not signed in.' }
    })
    const preload = { requestSessionSettings: () => Promise.resolve(failure) } as unknown as SloDesktopPreloadBridge
    const bridge = createDesktopBridge({ preload })

    const thrown: unknown = await bridge
      .requestSessionSettings({
        sessionId: '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f61',
        clientRequestId: '5d1f0c2e-8a7b-4e3d-9c1a-2b3c4d5e6f72',
        modelName: 'gpt-5.5'
      })
      .catch((error: unknown) => error)

    expect(thrown).toBeInstanceOf(DesktopBridgeError)
    expect((thrown as DesktopBridgeError).code).toBe('model_unavailable')
  })

  it('unwraps the model list of a success envelope', async () => {
    const preload = { listModels: () => Promise.resolve({ ok: true, value: [] }) } as unknown as SloDesktopPreloadBridge

    await expect(createDesktopBridge({ preload }).listModels()).resolves.toEqual([])
  })
})

/** 113.a.2.7 §6: copyText resolves on success and throws DesktopBridgeError with the code on failure. */
describe('createDesktopBridge copyText', () => {
  it('resolves when the envelope succeeds', async () => {
    const preload = { copyText: () => Promise.resolve({ ok: true, value: undefined }) } as unknown as SloDesktopPreloadBridge

    await expect(createDesktopBridge({ preload }).copyText({ text: 'id' })).resolves.toBeUndefined()
  })

  it('throws DesktopBridgeError carrying invalid_request when main refuses the text', async () => {
    const failure = structuredClone({ ok: false as const, error: { code: 'invalid_request' as const, message: 'too long' } })
    const preload = { copyText: () => Promise.resolve(failure) } as unknown as SloDesktopPreloadBridge

    const thrown: unknown = await createDesktopBridge({ preload }).copyText({ text: 'id' }).catch((error: unknown) => error)

    expect(thrown).toBeInstanceOf(DesktopBridgeError)
    expect((thrown as DesktopBridgeError).code).toBe('invalid_request')
  })
})

/** 113.a.2.9 §6, §11.2: the six node methods unwrap like the others; `listModels` forwards its node input. */
describe('createDesktopBridge node methods', () => {
  const ADD_INPUT: AddRemoteNodeInput = {
    label: 'devbox',
    sshHost: 'devbox',
    sshPort: null,
    sshUser: null,
    identityFile: null,
    sloPath: null
  }
  const REMOTE_NODE_ID: string = '0b7e6c52-9f1a-4d4e-8c2b-3a5f6e7d8c90'
  const LOCAL_NODE: NodeView = {
    nodeId: 'local',
    kind: 'local',
    label: 'Local',
    target: null,
    state: 'connected',
    failure: null,
    nextAttemptAt: null,
    sessionsReadAt: null
  }

  const NODE_REFUSALS: readonly {
    readonly method: keyof SloDesktopBridge
    readonly code: DesktopErrorCode
    readonly call: (bridge: SloDesktopBridge) => Promise<unknown>
  }[] = [
    { method: 'listNodes', code: 'helper_unavailable', call: (bridge: SloDesktopBridge): Promise<unknown> => bridge.listNodes() },
    { method: 'addRemoteNode', code: 'node_already_added', call: (bridge: SloDesktopBridge): Promise<unknown> => bridge.addRemoteNode(ADD_INPUT) },
    {
      method: 'removeRemoteNode',
      code: 'node_not_found',
      call: (bridge: SloDesktopBridge): Promise<unknown> => bridge.removeRemoteNode({ nodeId: REMOTE_NODE_ID })
    },
    {
      method: 'connectRemoteNode',
      code: 'node_not_found',
      call: (bridge: SloDesktopBridge): Promise<unknown> => bridge.connectRemoteNode({ nodeId: REMOTE_NODE_ID })
    },
    {
      method: 'disconnectRemoteNode',
      code: 'node_not_found',
      call: (bridge: SloDesktopBridge): Promise<unknown> => bridge.disconnectRemoteNode({ nodeId: REMOTE_NODE_ID })
    }
  ]

  it('WHEN the preload answers the node list THEN the bridge resolves the nodes', async () => {
    const preload = { listNodes: () => Promise.resolve({ ok: true, value: [LOCAL_NODE] }) } as unknown as SloDesktopPreloadBridge

    await expect(createDesktopBridge({ preload }).listNodes()).resolves.toEqual([LOCAL_NODE])
  })

  it.each(NODE_REFUSALS)(
    'WHEN $method is refused THEN it throws DesktopBridgeError carrying $code',
    async ({ method, code, call }: (typeof NODE_REFUSALS)[number]) => {
      const failure = structuredClone({ ok: false as const, error: { code, message: 'refused' } })
      const preload = { [method]: () => Promise.resolve(failure) } as unknown as SloDesktopPreloadBridge

      const thrown: unknown = await call(createDesktopBridge({ preload })).catch((error: unknown) => error)

      expect(thrown).toBeInstanceOf(DesktopBridgeError)
      expect((thrown as DesktopBridgeError).code).toBe(code)
    }
  )

  it('WHEN listModels is given a node THEN the preload receives that node input', async () => {
    const listModels = vi.fn(() => Promise.resolve({ ok: true as const, value: [] }))
    const preload = { listModels } as unknown as SloDesktopPreloadBridge

    await createDesktopBridge({ preload }).listModels({ nodeId: REMOTE_NODE_ID })

    expect(listModels).toHaveBeenCalledWith({ nodeId: REMOTE_NODE_ID })
  })

  it('WHEN a listener subscribes to node status THEN the bridge passes it to the preload and returns the preload disposer', () => {
    const dispose = vi.fn()
    const onNodeStatus = vi.fn(() => dispose)
    const preload = { onNodeStatus } as unknown as SloDesktopPreloadBridge
    const listener = vi.fn()

    const stop: () => void = createDesktopBridge({ preload }).onNodeStatus(listener)

    expect(onNodeStatus).toHaveBeenCalledWith(listener)
    expect(stop).toBe(dispose)
  })
})

/** 113.a.2.9 §11.4 stand-in: with no helper, every node call fails with helper_unavailable and node status is a silent no-op. */
describe('createUnavailableBridge node methods', () => {
  it.each([
    { method: 'listNodes', call: (bridge: SloDesktopBridge): Promise<unknown> => bridge.listNodes() },
    {
      method: 'addRemoteNode',
      call: (bridge: SloDesktopBridge): Promise<unknown> =>
        bridge.addRemoteNode({ label: 'devbox', sshHost: 'devbox', sshPort: null, sshUser: null, identityFile: null, sloPath: null })
    },
    {
      method: 'removeRemoteNode',
      call: (bridge: SloDesktopBridge): Promise<unknown> => bridge.removeRemoteNode({ nodeId: '0b7e6c52-9f1a-4d4e-8c2b-3a5f6e7d8c90' })
    },
    {
      method: 'connectRemoteNode',
      call: (bridge: SloDesktopBridge): Promise<unknown> => bridge.connectRemoteNode({ nodeId: '0b7e6c52-9f1a-4d4e-8c2b-3a5f6e7d8c90' })
    },
    {
      method: 'disconnectRemoteNode',
      call: (bridge: SloDesktopBridge): Promise<unknown> => bridge.disconnectRemoteNode({ nodeId: '0b7e6c52-9f1a-4d4e-8c2b-3a5f6e7d8c90' })
    }
  ])(
    'WHEN $method is called THEN it rejects with helper_unavailable',
    async ({ call }: { readonly call: (bridge: SloDesktopBridge) => Promise<unknown> }) => {
      const thrown: unknown = await call(createUnavailableBridge()).catch((error: unknown) => error)

      expect(thrown).toBeInstanceOf(DesktopBridgeError)
      expect((thrown as DesktopBridgeError).code).toBe('helper_unavailable')
    }
  )

  it('WHEN a listener subscribes to node status THEN it is never called and the disposer is a no-op', () => {
    const listener = vi.fn()

    const stop: () => void = createUnavailableBridge().onNodeStatus(listener)

    expect(() => stop()).not.toThrow()
    expect(listener).not.toHaveBeenCalled()
  })
})

/** 113.a.2.8 §9.8: the six sign-in methods unwrap their envelopes; the update subscription passes through. */
describe('createDesktopBridge provider authentication methods', () => {
  const ATTEMPT_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f01'
  const PROVIDER_ROW: ProviderAuthentication = {
    provider: 'openai',
    displayName: 'OpenAI (ChatGPT)',
    methods: ['browser_authorization', 'device_authorization', 'api_key'],
    state: 'signed_out',
    source: null,
    authType: null,
    subject: null,
    expiresAt: null,
    notice: null
  }

  it('WHEN the preload lists providers THEN the bridge resolves the provider rows', async () => {
    const preload = { listProviderAuthentications: () => Promise.resolve({ ok: true, value: [PROVIDER_ROW] }) } as unknown as SloDesktopPreloadBridge

    await expect(createDesktopBridge({ preload }).listProviderAuthentications()).resolves.toEqual([PROVIDER_ROW])
  })

  it.each([
    {
      method: 'startProviderSignIn' as const,
      call: (bridge: SloDesktopBridge): Promise<void> =>
        bridge.startProviderSignIn({ attemptId: ATTEMPT_ID, provider: 'openai', method: 'device_authorization' })
    },
    {
      method: 'submitAuthorizationResponse' as const,
      call: (bridge: SloDesktopBridge): Promise<void> =>
        bridge.submitAuthorizationResponse({ attemptId: ATTEMPT_ID, authorizationResponse: 'code#state' })
    },
    { method: 'cancelProviderSignIn' as const, call: (bridge: SloDesktopBridge): Promise<void> => bridge.cancelProviderSignIn({ attemptId: ATTEMPT_ID }) },
    { method: 'openAuthorizationPage' as const, call: (bridge: SloDesktopBridge): Promise<void> => bridge.openAuthorizationPage({ attemptId: ATTEMPT_ID }) },
    { method: 'copyAuthorizationLink' as const, call: (bridge: SloDesktopBridge): Promise<void> => bridge.copyAuthorizationLink({ attemptId: ATTEMPT_ID }) }
  ])(
    'WHEN $method is refused THEN it throws DesktopBridgeError carrying the refusal code',
    async ({ method, call }: { readonly method: keyof SloDesktopPreloadBridge; readonly call: (bridge: SloDesktopBridge) => Promise<void> }) => {
      const failure = structuredClone({ ok: false as const, error: { code: 'sign_in_not_found' as const, message: 'No browser sign-in is waiting for a response.' } })
      const preload = { [method]: () => Promise.resolve(failure) } as unknown as SloDesktopPreloadBridge

      const thrown: unknown = await call(createDesktopBridge({ preload })).catch((error: unknown) => error)

      expect(thrown).toBeInstanceOf(DesktopBridgeError)
      expect((thrown as DesktopBridgeError).code).toBe('sign_in_not_found')
    }
  )

  it('WHEN a sign-in method succeeds THEN the bridge forwards its input to the preload unchanged', async () => {
    const startProviderSignIn = vi.fn(() => Promise.resolve({ ok: true as const, value: undefined }))
    const preload = { startProviderSignIn } as unknown as SloDesktopPreloadBridge
    const input = { attemptId: ATTEMPT_ID, provider: 'kimi_for_coding' as const, method: 'api_key' as const, apiKey: 'sk-test' }

    await createDesktopBridge({ preload }).startProviderSignIn(input)

    expect(startProviderSignIn).toHaveBeenCalledWith(input)
  })

  it('WHEN a listener subscribes to sign-in updates THEN the bridge passes it to the preload and returns the preload disposer', () => {
    const dispose = vi.fn()
    const onProviderSignInUpdate = vi.fn(() => dispose)
    const preload = { onProviderSignInUpdate } as unknown as SloDesktopPreloadBridge
    const listener = vi.fn()

    const stop: () => void = createDesktopBridge({ preload }).onProviderSignInUpdate(listener)

    expect(onProviderSignInUpdate).toHaveBeenCalledWith(listener)
    expect(stop).toBe(dispose)
  })
})

/** 113.a.2.8 §9.8: with no helper, every sign-in call rejects with helper_unavailable and updates are a silent no-op. */
describe('createUnavailableBridge provider authentication methods', () => {
  const ATTEMPT_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f01'

  it.each([
    { method: 'listProviderAuthentications', call: (bridge: SloDesktopBridge): Promise<unknown> => bridge.listProviderAuthentications() },
    {
      method: 'startProviderSignIn',
      call: (bridge: SloDesktopBridge): Promise<unknown> => bridge.startProviderSignIn({ attemptId: ATTEMPT_ID, provider: 'openai', method: 'browser_authorization' })
    },
    {
      method: 'submitAuthorizationResponse',
      call: (bridge: SloDesktopBridge): Promise<unknown> => bridge.submitAuthorizationResponse({ attemptId: ATTEMPT_ID, authorizationResponse: 'code' })
    },
    { method: 'cancelProviderSignIn', call: (bridge: SloDesktopBridge): Promise<unknown> => bridge.cancelProviderSignIn({ attemptId: ATTEMPT_ID }) },
    { method: 'openAuthorizationPage', call: (bridge: SloDesktopBridge): Promise<unknown> => bridge.openAuthorizationPage({ attemptId: ATTEMPT_ID }) },
    { method: 'copyAuthorizationLink', call: (bridge: SloDesktopBridge): Promise<unknown> => bridge.copyAuthorizationLink({ attemptId: ATTEMPT_ID }) }
  ])(
    'WHEN $method is called THEN it rejects with helper_unavailable',
    async ({ call }: { readonly call: (bridge: SloDesktopBridge) => Promise<unknown> }) => {
      const thrown: unknown = await call(createUnavailableBridge()).catch((error: unknown) => error)

      expect(thrown).toBeInstanceOf(DesktopBridgeError)
      expect((thrown as DesktopBridgeError).code).toBe('helper_unavailable')
    }
  )

  it('WHEN a listener subscribes to sign-in updates THEN it is never called and the disposer is a no-op', () => {
    const listener = vi.fn()

    const stop: () => void = createUnavailableBridge().onProviderSignInUpdate(listener)

    expect(() => stop()).not.toThrow()
    expect(listener).not.toHaveBeenCalled()
  })
})

/** 114.a.4 §6.4: the workspace methods unwrap their envelopes like every other bridge method. */
describe('createDesktopBridge workspace methods', () => {
  it('WHEN main refuses a path THEN readWorkspaceFile throws DesktopBridgeError with the helper code', async () => {
    const failure: BridgeResult<never> = structuredClone({
      ok: false as const,
      error: { code: 'path_outside_worktree' as const, message: "This path is outside the session's worktree." }
    })
    const preload = { readWorkspaceFile: () => Promise.resolve(failure) } as unknown as SloDesktopPreloadBridge

    const error: unknown = await createDesktopBridge({ preload })
      .readWorkspaceFile({ sessionId: '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f61', path: '../x' })
      .catch((caught: unknown) => caught)

    expect((error as DesktopBridgeError).code).toBe('path_outside_worktree')
  })

  it('WHEN the bridge is unavailable THEN every workspace method rejects with helper_unavailable', async () => {
    const bridge: SloDesktopBridge = createUnavailableBridge()
    const input = { sessionId: '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f61' }

    for (const call of [
      () => bridge.readWorkspaceFile({ ...input, path: 'a' }),
      () => bridge.listWorkspaceDirectory({ ...input, directory: '' }),
      () => bridge.listWorkspaceFiles(input),
      () => bridge.statWorkspacePaths({ ...input, paths: ['a'] }),
      () => bridge.readWorkspaceHeadText({ ...input, path: 'a' }),
      () => bridge.readWorkspaceGitStatus(input)
    ]) {
      await expect(call()).rejects.toMatchObject({ code: 'helper_unavailable' })
    }
  })
})
