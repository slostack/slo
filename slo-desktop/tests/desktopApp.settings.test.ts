// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { DesktopBridgeError, LOCAL_NODE_ID, type HostStartResult, type ModelOption, type SessionSettings } from '../src/shared/contract'
import {
  buildSidebarSession,
  createScriptedBridge,
  mountDesktopApp,
  type MountedDesktopApp,
  type ScriptedDesktopBridge
} from './fixtures/scriptedDesktopBridge'

/**
 * 113.a.2.5 A16 and §6: choosing a model on a stopped session resumes it first and then sends exactly
 * one request; a failed resume sends none; a headless session cannot be changed at all. Settings reads
 * follow the app's out-of-order rule: only the newest answer applies.
 */

const LIVE_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f51'
const STOPPED_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f52'
const HEADLESS_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f53'
const CLIENT_REQUEST_ID = '5d1f0c2e-8a7b-4e3d-9c1a-2b3c4d5e6f90' as const
const GPT: ModelOption = {
  modelName: 'gpt-5.5',
  displayName: 'GPT 5.5',
  provider: 'openai',
  reasoningLevels: ['minimal', 'xhigh'],
  defaultReasoningLevel: 'xhigh'
}
const OPUS: ModelOption = { ...GPT, modelName: 'claude-opus-5-5', displayName: 'Claude Opus 5.5', provider: 'anthropic', reasoningLevels: ['low', 'high'] }

let mounted: MountedDesktopApp | null = null

beforeEach(() => {
  vi.spyOn(globalThis.crypto, 'randomUUID').mockReturnValue(CLIENT_REQUEST_ID)
})

afterEach(() => {
  mounted?.dispose()
  mounted = null
  vi.restoreAllMocks()
})

function mountSelected({ sessionId, availability }: { readonly sessionId: string; readonly availability: 'live' | 'stopped' | 'headless' }): {
  readonly scripted: ScriptedDesktopBridge
  readonly root: HTMLElement
} {
  const scripted: ScriptedDesktopBridge = createScriptedBridge({
    sessions: [buildSidebarSession({ sessionId, label: 'Session', availability })],
    preferences: { selectedSessionId: sessionId, sidebarWidthPx: 300 }
  })
  scripted.script.models = [OPUS, GPT]
  mounted = mountDesktopApp({ bridge: scripted.bridge })
  return { scripted, root: mounted.root }
}

function modelChip(root: HTMLElement): HTMLButtonElement {
  return root.querySelector<HTMLButtonElement>('[data-chip="model"]')!
}

async function chooseModel({ root, modelName }: { readonly root: HTMLElement; readonly modelName: string }): Promise<void> {
  await vi.waitFor(() => expect(modelChip(root).disabled).toBe(false))
  modelChip(root).click()
  await vi.waitFor(() => expect(root.querySelector(`[data-model-name="${modelName}"]`)).not.toBeNull())
  root.querySelector<HTMLElement>(`[data-model-name="${modelName}"]`)!.click()
}

describe('DesktopApp settings chips (113.a.2.5 A16)', () => {
  it('reads the settings of the selected session and shows them in the chips', async () => {
    const { scripted, root } = mountSelected({ sessionId: LIVE_ID, availability: 'live' })

    await vi.waitFor(() => expect(modelChip(root).textContent).toContain('claude-opus-5-5'))
    expect(root.querySelector('[data-chip="reasoning"]')!.textContent).toContain('high')
    expect(scripted.callsTo('getSessionSettings')[0].input).toEqual({ sessionId: LIVE_ID, nodeId: LOCAL_NODE_ID })
  })

  it('requests the change on a live session without resuming it, and re-reads the settings once applied', async () => {
    const { scripted, root } = mountSelected({ sessionId: LIVE_ID, availability: 'live' })
    scripted.script.getSettingsReceipt = async ({ clientRequestId }) => ({
      clientRequestId,
      sessionId: LIVE_ID,
      state: 'applied',
      outcomeMessage: null
    })
    await vi.waitFor(() => expect(modelChip(root).textContent).toContain('claude-opus-5-5'))
    const readsBefore: number = scripted.callsTo('getSessionSettings').length
    scripted.script.getSessionSettings = async (): Promise<SessionSettings> => ({
      modelName: 'gpt-5.5',
      reasoningLevel: 'xhigh',
      source: 'live',
      canChange: true
    })

    await chooseModel({ root, modelName: 'gpt-5.5' })

    await vi.waitFor(() => expect(modelChip(root).textContent).toBe('gpt-5.5'))
    expect(scripted.callsTo('resumeSession')).toHaveLength(0)
    expect(scripted.callsTo('requestSessionSettings')).toHaveLength(1)
    expect(scripted.callsTo('requestSessionSettings')[0].input).toEqual({
      sessionId: LIVE_ID,
      nodeId: LOCAL_NODE_ID,
      clientRequestId: CLIENT_REQUEST_ID,
      modelName: 'gpt-5.5'
    })
    expect(scripted.callsTo('getSessionSettings').length).toBeGreaterThan(readsBefore)
  })

  it('shows the chip as pending while the owner has not applied the change', async () => {
    const { scripted, root } = mountSelected({ sessionId: LIVE_ID, availability: 'live' })
    scripted.script.getSettingsReceipt = async ({ clientRequestId }) => ({
      clientRequestId,
      sessionId: LIVE_ID,
      state: 'pending',
      outcomeMessage: null
    })

    await chooseModel({ root, modelName: 'gpt-5.5' })

    await vi.waitFor(() => expect(modelChip(root).textContent).toBe('gpt-5.5…'))
    expect(modelChip(root).title).toBe('Applies after queued prompts')
  })

  it('keeps a pending mark with its own session when the user switches sessions', async () => {
    const otherId: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f54'
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [
        buildSidebarSession({ sessionId: LIVE_ID, label: 'First', availability: 'live' }),
        buildSidebarSession({ sessionId: otherId, label: 'Second', availability: 'live' })
      ],
      preferences: { selectedSessionId: LIVE_ID, sidebarWidthPx: 300 }
    })
    scripted.script.models = [OPUS, GPT]
    scripted.script.getSettingsReceipt = async ({ clientRequestId }) => ({ clientRequestId, sessionId: LIVE_ID, state: 'pending', outcomeMessage: null })
    mounted = mountDesktopApp({ bridge: scripted.bridge })
    const root: HTMLElement = mounted.root
    const sessionButton = (sessionId: string): HTMLButtonElement =>
      root.querySelector<HTMLButtonElement>(`button[data-control="session"][data-session-id="${sessionId}"]`)!
    await chooseModel({ root, modelName: 'gpt-5.5' })
    await vi.waitFor(() => expect(modelChip(root).textContent).toBe('gpt-5.5…'))

    sessionButton(otherId).click()
    await vi.waitFor(() => expect(modelChip(root).textContent).toBe('claude-opus-5-5'))
    sessionButton(LIVE_ID).click()

    await vi.waitFor(() => expect(modelChip(root).textContent).toBe('gpt-5.5…'))
  })

  it('resumes a stopped session first, then sends exactly one request', async () => {
    const { scripted, root } = mountSelected({ sessionId: STOPPED_ID, availability: 'stopped' })

    await chooseModel({ root, modelName: 'gpt-5.5' })

    await vi.waitFor(() => expect(scripted.callsTo('requestSessionSettings')).toHaveLength(1))
    const order: string[] = scripted.calls
      .map((call) => call.method)
      .filter((method) => method === 'resumeSession' || method === 'requestSessionSettings')
    expect(order).toEqual(['resumeSession', 'requestSessionSettings'])
    expect(scripted.callsTo('resumeSession')[0].input).toEqual({ sessionId: STOPPED_ID, nodeId: LOCAL_NODE_ID })
    expect(scripted.callsTo('requestSessionSettings')[0].input).toMatchObject({ sessionId: STOPPED_ID, modelName: 'gpt-5.5' })
  })

  it('ignores a second choice while the stopped session is still resuming, so the host starts once', async () => {
    const { scripted, root } = mountSelected({ sessionId: STOPPED_ID, availability: 'stopped' })
    let finishResume: (result: HostStartResult) => void = (): void => undefined
    scripted.script.resumeSession = (): Promise<HostStartResult> => new Promise((resolve) => (finishResume = resolve))

    await chooseModel({ root, modelName: 'gpt-5.5' })
    await vi.waitFor(() => expect(scripted.callsTo('resumeSession')).toHaveLength(1))
    await chooseModel({ root, modelName: 'claude-opus-5-5' })
    finishResume({ outcome: 'ready', sessionId: STOPPED_ID })

    await vi.waitFor(() => expect(scripted.callsTo('requestSessionSettings')).toHaveLength(1))
    await new Promise<void>((resolve) => setTimeout(resolve, 20))
    expect(scripted.callsTo('resumeSession')).toHaveLength(1)
    expect(scripted.callsTo('requestSessionSettings')).toHaveLength(1)
    expect(scripted.callsTo('requestSessionSettings')[0].input).toMatchObject({ sessionId: STOPPED_ID, modelName: 'gpt-5.5' })
  })

  it('sends no request and shows the reason when the resume failed', async () => {
    const { scripted, root } = mountSelected({ sessionId: STOPPED_ID, availability: 'stopped' })
    scripted.script.resumeSession = async (): Promise<HostStartResult> => ({
      outcome: 'failed',
      code: 'start_failed',
      message: 'The session host did not start.'
    })

    await chooseModel({ root, modelName: 'gpt-5.5' })

    await vi.waitFor(() => expect(root.querySelector('.toast')?.textContent).toBe('The session host did not start.'))
    expect(scripted.callsTo('requestSessionSettings')).toHaveLength(0)
  })

  it('sends no request when another process already owns the session', async () => {
    const { scripted, root } = mountSelected({ sessionId: STOPPED_ID, availability: 'stopped' })
    scripted.script.resumeSession = async ({ sessionId }): Promise<HostStartResult> => ({ outcome: 'owned_elsewhere', sessionId })

    await chooseModel({ root, modelName: 'gpt-5.5' })
    await vi.waitFor(() => expect(scripted.callsTo('resumeSession')).toHaveLength(1))
    await new Promise<void>((resolve) => setTimeout(resolve, 20))

    expect(scripted.callsTo('requestSessionSettings')).toHaveLength(0)
  })

  it('sends no request when the resume call itself rejects', async () => {
    const { scripted, root } = mountSelected({ sessionId: STOPPED_ID, availability: 'stopped' })
    scripted.script.resumeSession = async (): Promise<HostStartResult> => {
      throw new DesktopBridgeError({ code: 'helper_unavailable', message: 'Helper is down.' })
    }

    await chooseModel({ root, modelName: 'gpt-5.5' })

    await vi.waitFor(() => expect(root.querySelector('.toast')?.textContent).toContain('Helper is down.'))
    expect(scripted.callsTo('requestSessionSettings')).toHaveLength(0)
  })

  it('keeps the chips read-only for a headless session and never loads models or requests', async () => {
    const { scripted, root } = mountSelected({ sessionId: HEADLESS_ID, availability: 'headless' })
    await vi.waitFor(() => expect(scripted.callsTo('getSessionSettings').length).toBeGreaterThan(0))
    await vi.waitFor(() => expect(modelChip(root).title).toBe('Running in slo run or a workflow'))

    modelChip(root).click()
    await new Promise<void>((resolve) => setTimeout(resolve, 20))

    expect(modelChip(root).disabled).toBe(true)
    expect(scripted.callsTo('listModels')).toHaveLength(0)
    expect(scripted.callsTo('requestSessionSettings')).toHaveLength(0)
    expect(scripted.callsTo('resumeSession')).toHaveLength(0)
  })

  it('applies only the newest settings read when answers arrive out of order', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [buildSidebarSession({ sessionId: LIVE_ID, label: 'Session', availability: 'live' })],
      preferences: { selectedSessionId: LIVE_ID, sidebarWidthPx: 300 }
    })
    const answers: ((settings: SessionSettings) => void)[] = []
    scripted.script.getSessionSettings = (): Promise<SessionSettings> => new Promise((resolve) => answers.push(resolve))
    mounted = mountDesktopApp({ bridge: scripted.bridge })
    await vi.waitFor(() => expect(answers.length).toBeGreaterThan(0)) // the reads of select and of the first refresh
    const readsBeforeRefresh: number = answers.length
    window.dispatchEvent(new Event('focus')) // a sidebar refresh starts one more read
    await vi.waitFor(() => expect(answers.length).toBeGreaterThan(readsBeforeRefresh))

    answers[answers.length - 1]({ modelName: 'newer-model', reasoningLevel: 'high', source: 'live', canChange: true })
    await vi.waitFor(() => expect(modelChip(mounted!.root).textContent).toContain('newer-model'))
    answers[0]({ modelName: 'older-model', reasoningLevel: 'low', source: 'live', canChange: true })
    await new Promise<void>((resolve) => setTimeout(resolve, 20))

    expect(modelChip(mounted.root).textContent).toContain('newer-model')
    expect(modelChip(mounted.root).textContent).not.toContain('older-model')
  })
})
