// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  DesktopBridgeError,
  LOCAL_NODE_ID,
  type ModelOption,
  type SessionRef,
  type SessionSettings,
  type SettingsReceipt
} from '../src/shared/contract'
import {
  SettingsChips,
  type PendingSettingsChange,
  type SettingsChipsState,
  type SettingsChoice
} from '../src/renderer/src/chat/settingsChips'
import { SettingsChangeTracker, type SettingsChangeTimings } from '../src/renderer/src/chat/settingsChangeTracker'
import { buildSidebarSession, createScriptedBridge, type ScriptedDesktopBridge } from './fixtures/scriptedDesktopBridge'

/**
 * 113.a.2.5 A15: the chips render the states of §4.5 and §5.9, and the tracker turns a request into
 * a pending chip, then a settled value or a message. Timings are short real values, never fake timers.
 */

const SESSION_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f41'
const SESSION_REF: SessionRef = { nodeId: LOCAL_NODE_ID, sessionId: SESSION_ID }
const OPUS: ModelOption = {
  modelName: 'claude-opus-5-5',
  displayName: 'Claude Opus 5.5',
  provider: 'anthropic',
  reasoningLevels: ['low', 'high'],
  defaultReasoningLevel: 'high'
}
const SONNET: ModelOption = { ...OPUS, modelName: 'claude-sonnet-5-5', displayName: 'Claude Sonnet 5.5', reasoningLevels: ['off', 'medium', 'max'] }
const GPT: ModelOption = {
  modelName: 'gpt-5.5',
  displayName: 'GPT 5.5',
  provider: 'openai',
  reasoningLevels: ['minimal', 'xhigh'],
  defaultReasoningLevel: 'xhigh'
}
const FIXED: ModelOption = { ...GPT, modelName: 'fixed-model', displayName: 'Fixed', reasoningLevels: [] }
const LIVE_SETTINGS: SessionSettings = { modelName: OPUS.modelName, reasoningLevel: 'high', source: 'live', canChange: true }

interface MountedChips {
  readonly root: HTMLElement
  readonly chips: SettingsChips
  readonly chosen: SettingsChoice[]
  readonly loadModels: ReturnType<typeof vi.fn>
}

const mountedRoots: HTMLElement[] = []

function mountChips({ models = [OPUS, SONNET, GPT] }: { readonly models?: ModelOption[] } = {}): MountedChips {
  const root: HTMLElement = document.createElement('div')
  document.body.append(root)
  mountedRoots.push(root)
  const chosen: SettingsChoice[] = []
  const loadModels = vi.fn(async (): Promise<ModelOption[]> => models)
  const chips: SettingsChips = new SettingsChips({ root, onChoose: (choice: SettingsChoice): void => void chosen.push(choice), loadModels })
  return { root, chips, chosen, loadModels }
}

function liveState(overrides: Partial<SettingsChipsState> = {}): SettingsChipsState {
  return { settings: LIVE_SETTINGS, pending: null, canChange: true, availability: 'live', readOnlyReason: null, ...overrides }
}

function chip(root: HTMLElement, name: 'model' | 'reasoning'): HTMLButtonElement {
  const element: HTMLButtonElement | null = root.querySelector<HTMLButtonElement>(`[data-chip="${name}"]`)
  if (element === null) throw new Error(`The ${name} chip is not rendered`)
  return element
}

function pendingModel(modelName: string): PendingSettingsChange {
  return { session: SESSION_REF, choice: { modelName } }
}

function menuItems(root: HTMLElement, attribute: 'data-model-name' | 'data-reasoning-level'): string[] {
  return [...root.querySelectorAll(`.settings-menu [${attribute}]`)].map((item) => item.getAttribute(attribute) ?? '')
}

afterEach(() => {
  for (const root of mountedRoots.splice(0)) root.remove()
})

/** 114.b.P §5.3: the command menu opens a chip's menu for /model and /reasoning. */
describe('SettingsChips.open', () => {
  it('opens the named menu when its chip could, and says so', async () => {
    const { root, chips } = mountChips()
    chips.update(liveState())

    expect(chips.open({ name: 'reasoning' })).toBe(true)

    expect(chip(root, 'reasoning').getAttribute('aria-expanded')).toBe('true')
    await vi.waitFor(() => expect(menuItems(root, 'data-reasoning-level')).toEqual(['low', 'high']))
  })

  it('opens nothing for a chip that cannot change, and says so', () => {
    const { root, chips } = mountChips()
    chips.update(liveState({ canChange: false, availability: 'stopped', settings: { ...LIVE_SETTINGS, source: 'saved', canChange: false } }))

    expect(chips.open({ name: 'reasoning' })).toBe(false)

    expect(root.querySelector('.settings-menu')).toBeNull()
  })

  it('keeps an open menu open', () => {
    const { root, chips } = mountChips()
    chips.update(liveState())
    chips.open({ name: 'model' })

    expect(chips.open({ name: 'model' })).toBe(true)

    expect(root.querySelector('.settings-menu--model')).not.toBeNull()
  })
})

describe('SettingsChips rendering', () => {
  it('shows the model and the reasoning level of a live session', () => {
    const { root, chips } = mountChips()

    chips.update(liveState())

    expect(chip(root, 'model').textContent).toContain('claude-opus-5-5')
    expect(chip(root, 'reasoning').textContent).toContain('high')
    expect(chip(root, 'model').disabled).toBe(false)
    expect(chip(root, 'reasoning').disabled).toBe(false)
  })

  it('renders a dash when the level is not known', () => {
    const { root, chips } = mountChips()

    chips.update(liveState({ settings: { ...LIVE_SETTINGS, reasoningLevel: null, source: 'saved' } }))

    expect(chip(root, 'reasoning').textContent).toContain('—')
  })

  it('makes both chips read-only with the headless title and opens no menu', () => {
    const { root, chips, loadModels } = mountChips()
    chips.update(liveState({ canChange: false, availability: 'headless', settings: { ...LIVE_SETTINGS, source: 'saved', canChange: false } }))

    chip(root, 'model').click()

    expect(chip(root, 'model').disabled).toBe(true)
    expect(chip(root, 'reasoning').disabled).toBe(true)
    expect(chip(root, 'model').title).toBe('Running in slo run or a workflow')
    expect(root.querySelector('.settings-menu')).toBeNull()
    expect(loadModels).not.toHaveBeenCalled()
  })

  it('keeps the model chip usable on a stopped session and disables the reasoning chip', () => {
    const { root, chips } = mountChips()

    chips.update(liveState({ canChange: false, availability: 'stopped', settings: { ...LIVE_SETTINGS, reasoningLevel: null, source: 'saved', canChange: false } }))

    expect(chip(root, 'model').disabled).toBe(false)
    expect(chip(root, 'model').title).toBe('Choose a model to resume this session')
    expect(chip(root, 'reasoning').disabled).toBe(true)
    expect(chip(root, 'reasoning').title).toBe('Choose a model to resume this session')
  })

  it('WHEN the session cannot take changes from this desktop THEN both chips are disabled, carry the reason and open no menu', () => {
    const { root, chips, loadModels } = mountChips()
    const reason: string = 'Stopped on a remote node. Resume it there with slo --resume to send from here.'
    chips.update(
      liveState({
        canChange: false,
        availability: 'stopped',
        readOnlyReason: reason,
        settings: { ...LIVE_SETTINGS, reasoningLevel: null, source: 'saved', canChange: false }
      })
    )

    chip(root, 'model').click()

    expect(chip(root, 'model').disabled).toBe(true)
    expect(chip(root, 'reasoning').disabled).toBe(true)
    expect(chip(root, 'model').title).toBe(reason)
    expect(chip(root, 'reasoning').title).toBe(reason)
    expect(root.querySelector('.settings-menu')).toBeNull()
    expect(loadModels).not.toHaveBeenCalled()
  })

  it('WHEN a menu is open and the session stops taking changes THEN the menu closes', async () => {
    const { root, chips } = mountChips()
    chips.update(liveState())
    chip(root, 'model').click()
    await vi.waitFor(() => expect(root.querySelector('.settings-menu')).not.toBeNull())

    chips.update(liveState({ readOnlyReason: 'This node is not connected.' }))

    expect(root.querySelector('.settings-menu')).toBeNull()
    expect(chip(root, 'model').disabled).toBe(true)
  })

  it('marks a pending model with an ellipsis and the queue title', () => {
    const { root, chips } = mountChips()

    chips.update(liveState({ pending: pendingModel('gpt-5.5') }))

    expect(chip(root, 'model').textContent).toContain('gpt-5.5…')
    expect(chip(root, 'model').title).toBe('Applies after queued prompts')
    expect(chip(root, 'reasoning').textContent).not.toContain('…')
  })

  it('marks a pending level on the reasoning chip only', () => {
    const { root, chips } = mountChips()

    chips.update(liveState({ pending: { session: SESSION_REF, choice: { reasoningLevel: 'low' } } }))

    expect(chip(root, 'reasoning').textContent).toContain('low…')
    expect(chip(root, 'reasoning').title).toBe('Applies after queued prompts')
    expect(chip(root, 'model').textContent).not.toContain('…')
  })

  it('shows loading dashes and no menu while the settings are not read yet', () => {
    const { root, chips } = mountChips()

    chips.update(liveState({ settings: null }))

    expect(chip(root, 'model').textContent).toContain('—')
    expect(chip(root, 'model').disabled).toBe(true)
  })
})

describe('SettingsChips menus', () => {
  it('lists models grouped by provider and filters them as the user types', async () => {
    const { root, chips } = mountChips()
    chips.update(liveState())

    chip(root, 'model').click()
    await vi.waitFor(() => expect(menuItems(root, 'data-model-name')).toHaveLength(3))

    const groupTitles: string[] = [...root.querySelectorAll('.settings-menu__group-title')].map((title) => title.textContent ?? '')
    expect(groupTitles).toEqual(['anthropic', 'openai'])
    const filter: HTMLInputElement = root.querySelector<HTMLInputElement>('input[aria-label="Filter models"]')!
    filter.value = 'gpt'
    filter.dispatchEvent(new Event('input', { bubbles: true }))
    expect(menuItems(root, 'data-model-name')).toEqual(['gpt-5.5'])
  })

  it('sends the chosen model, closes the menu, and does not send anything before a choice', async () => {
    const { root, chips, chosen } = mountChips()
    chips.update(liveState())
    chip(root, 'model').click()
    await vi.waitFor(() => expect(menuItems(root, 'data-model-name')).toHaveLength(3))
    expect(chosen).toEqual([])

    root.querySelector<HTMLElement>('[data-model-name="gpt-5.5"]')!.click()

    expect(chosen).toEqual([{ modelName: 'gpt-5.5' }])
    expect(root.querySelector('.settings-menu')).toBeNull()
  })

  it('lists the levels of the current model and sends the chosen level', async () => {
    const { root, chips, chosen } = mountChips()
    chips.update(liveState())

    chip(root, 'reasoning').click()
    await vi.waitFor(() => expect(menuItems(root, 'data-reasoning-level')).toEqual(['low', 'high']))
    root.querySelector<HTMLElement>('[data-reasoning-level="low"]')!.click()

    expect(chosen).toEqual([{ reasoningLevel: 'low' }])
  })

  it('lists the levels of the pending model instead of the current one', async () => {
    const { root, chips } = mountChips()
    chips.update(liveState({ pending: pendingModel('gpt-5.5') }))

    chip(root, 'reasoning').click()

    await vi.waitFor(() => expect(menuItems(root, 'data-reasoning-level')).toEqual(['minimal', 'xhigh']))
  })

  it('keeps the pending model when the user also picks a level, so the second request does not replace the first', async () => {
    const { root, chips, chosen } = mountChips()
    chips.update(liveState({ pending: pendingModel('gpt-5.5') }))
    chip(root, 'reasoning').click()
    await vi.waitFor(() => expect(menuItems(root, 'data-reasoning-level')).toHaveLength(2))

    root.querySelector<HTMLElement>('[data-reasoning-level="xhigh"]')!.click()

    expect(chosen).toEqual([{ modelName: 'gpt-5.5', reasoningLevel: 'xhigh' }])
  })

  it('disables the reasoning chip for a model with no adjustable levels', async () => {
    const { root, chips } = mountChips({ models: [FIXED] })
    chips.update(liveState({ settings: { ...LIVE_SETTINGS, modelName: FIXED.modelName } }))

    chip(root, 'reasoning').click()

    await vi.waitFor(() => expect(chip(root, 'reasoning').disabled).toBe(true))
    expect(chip(root, 'reasoning').title).toBe('Reasoning is fixed for this model')
  })

  it('lists no levels for a stopped session even when the model has some', async () => {
    const { root, chips, loadModels } = mountChips()
    chips.update(liveState({ canChange: false, availability: 'stopped', settings: { ...LIVE_SETTINGS, reasoningLevel: null, source: 'saved', canChange: false } }))

    chip(root, 'reasoning').click()

    expect(root.querySelector('.settings-menu')).toBeNull()
    expect(loadModels).not.toHaveBeenCalled()
  })

  it('shows only the newest model list when two loads answer out of order', async () => {
    const root: HTMLElement = document.createElement('div')
    document.body.append(root)
    mountedRoots.push(root)
    const resolvers: ((models: ModelOption[]) => void)[] = []
    const chips: SettingsChips = new SettingsChips({
      root,
      onChoose: (): void => undefined,
      loadModels: (): Promise<ModelOption[]> => new Promise((resolve) => resolvers.push(resolve))
    })
    chips.update(liveState())
    chip(root, 'model').click() // first open
    chip(root, 'model').click() // closes
    chip(root, 'model').click() // second open, second load
    expect(resolvers).toHaveLength(2)

    resolvers[1]([GPT])
    await vi.waitFor(() => expect(menuItems(root, 'data-model-name')).toEqual(['gpt-5.5']))
    resolvers[0]([OPUS])
    await new Promise<void>((resolve) => setTimeout(resolve, 0))

    expect(menuItems(root, 'data-model-name')).toEqual(['gpt-5.5'])
  })

  it('shows why the list is missing when loading models fails', async () => {
    const root: HTMLElement = document.createElement('div')
    document.body.append(root)
    mountedRoots.push(root)
    const chips: SettingsChips = new SettingsChips({
      root,
      onChoose: (): void => undefined,
      loadModels: (): Promise<ModelOption[]> => Promise.reject(new DesktopBridgeError({ code: 'helper_unavailable', message: 'Helper is down.' }))
    })
    chips.update(liveState())

    chip(root, 'model').click()

    await vi.waitFor(() => expect(root.querySelector('.settings-menu')?.textContent).toContain('Helper is down.'))
  })

  it('keeps an open menu and its filter text when the app refreshes the chips', async () => {
    const { root, chips } = mountChips()
    chips.update(liveState())
    chip(root, 'model').click()
    await vi.waitFor(() => expect(menuItems(root, 'data-model-name')).toHaveLength(3))
    const filter: HTMLInputElement = root.querySelector<HTMLInputElement>('input[aria-label="Filter models"]')!
    filter.value = 'son'
    filter.dispatchEvent(new Event('input', { bubbles: true }))

    chips.update(liveState({ settings: { ...LIVE_SETTINGS, reasoningLevel: 'low' } }))

    expect(root.querySelector('input[aria-label="Filter models"]')).toBe(filter)
    expect(filter.value).toBe('son')
    expect(menuItems(root, 'data-model-name')).toEqual(['claude-sonnet-5-5'])
  })

  it('renders model and provider names from the helper as text, never as markup', async () => {
    const hostile: ModelOption = { ...GPT, modelName: '<img src=x onerror=alert(1)>', displayName: '<b>bold</b>', provider: '<i>p</i>' }
    const { root, chips } = mountChips({ models: [hostile] })
    chips.update(liveState({ settings: { ...LIVE_SETTINGS, modelName: hostile.modelName } }))

    chip(root, 'model').click()
    await vi.waitFor(() => expect(root.querySelector('.settings-menu__item')).not.toBeNull())

    expect(chip(root, 'model').textContent).toBe('<img src=x onerror=alert(1)>')
    expect(root.querySelector('.settings-menu__item')!.textContent).toBe('<b>bold</b>')
    expect(root.querySelector('img, b, i')).toBeNull()
  })

  it('closes the menu on Escape', async () => {
    const { root, chips } = mountChips()
    chips.update(liveState())
    chip(root, 'model').click()
    await vi.waitFor(() => expect(root.querySelector('.settings-menu')).not.toBeNull())

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))

    expect(root.querySelector('.settings-menu')).toBeNull()
  })
})

// ── SettingsChangeTracker ──────────────────────────────────────────────────────

const TIMINGS: SettingsChangeTimings = { pollIntervalMs: 5, giveUpAfterMs: 80 }
const CLIENT_REQUEST_ID = '5d1f0c2e-8a7b-4e3d-9c1a-2b3c4d5e6f80' as const

interface TrackerRun {
  readonly tracker: SettingsChangeTracker
  readonly scripted: ScriptedDesktopBridge
  readonly pendingChanges: (PendingSettingsChange | null)[]
  readonly settled: SettingsReceipt[]
  readonly notices: string[]
}

function receipt(state: SettingsReceipt['state'], outcomeMessage: string | null = null): SettingsReceipt {
  return { clientRequestId: CLIENT_REQUEST_ID, sessionId: SESSION_ID, state, outcomeMessage }
}

function startTracker(): TrackerRun {
  const scripted: ScriptedDesktopBridge = createScriptedBridge({
    sessions: [buildSidebarSession({ sessionId: SESSION_ID, label: 'Live', availability: 'live' })]
  })
  const pendingChanges: (PendingSettingsChange | null)[] = []
  const settled: SettingsReceipt[] = []
  const notices: string[] = []
  const tracker: SettingsChangeTracker = new SettingsChangeTracker({
    bridge: scripted.bridge,
    timings: TIMINGS,
    onChange: (pending): void => void pendingChanges.push(pending),
    onSettled: (settledReceipt): void => void settled.push(settledReceipt),
    onNotice: (message: string): void => void notices.push(message)
  })
  return { tracker, scripted, pendingChanges, settled, notices }
}

describe('SettingsChangeTracker', () => {
  beforeEach(() => {
    vi.spyOn(globalThis.crypto, 'randomUUID').mockReturnValue(CLIENT_REQUEST_ID)
  })
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('marks the change pending, sends only the chosen keys, then reports applied and clears the mark', async () => {
    const { tracker, scripted, pendingChanges, settled, notices } = startTracker()
    scripted.script.getSettingsReceipt = async () => receipt('applied')

    await tracker.request({ session: SESSION_REF, choice: { modelName: 'gpt-5.5' } })

    await vi.waitFor(() => expect(pendingChanges.at(-1)).toBeNull())
    expect(pendingChanges[0]).toEqual({ session: SESSION_REF, choice: { modelName: 'gpt-5.5' } })
    expect(scripted.callsTo('requestSessionSettings')[0].input).toEqual({
      sessionId: SESSION_ID,
      nodeId: LOCAL_NODE_ID,
      clientRequestId: CLIENT_REQUEST_ID,
      modelName: 'gpt-5.5'
    })
    expect(settled).toEqual([receipt('applied')])
    expect(notices).toEqual([])
  })

  it('keeps the pending mark until the settled handler has finished', async () => {
    const { scripted } = startTracker()
    scripted.script.getSettingsReceipt = async () => receipt('applied')
    const order: string[] = []
    const tracker: SettingsChangeTracker = new SettingsChangeTracker({
      bridge: scripted.bridge,
      timings: TIMINGS,
      onChange: (pending): void => void order.push(pending === null ? 'cleared' : 'pending'),
      onSettled: async (): Promise<void> => {
        await new Promise<void>((resolve) => setTimeout(resolve, 20))
        order.push('settled-done')
      },
      onNotice: (): void => undefined
    })

    await tracker.request({ session: SESSION_REF, choice: { reasoningLevel: 'low' } })

    await vi.waitFor(() => expect(order).toEqual(['pending', 'settled-done', 'cleared']))
  })

  it('shows Slo\'s reason when the change is refused, and settles nothing', async () => {
    const { tracker, scripted, pendingChanges, settled, notices } = startTracker()
    scripted.script.getSettingsReceipt = async () => receipt('refused', 'That model has no credential.')

    await tracker.request({ session: SESSION_REF, choice: { modelName: 'gpt-5.5' } })

    await vi.waitFor(() => expect(notices).toEqual(['That model has no credential.']))
    expect(pendingChanges.at(-1)).toBeNull()
    expect(settled).toEqual([])
  })

  it('tells the user the session stopped when the change is cancelled', async () => {
    const { tracker, scripted, pendingChanges, notices } = startTracker()
    scripted.script.getSettingsReceipt = async () => receipt('cancelled')

    await tracker.request({ session: SESSION_REF, choice: { modelName: 'gpt-5.5' } })

    await vi.waitFor(() => expect(notices).toEqual(['The session stopped before the change applied.']))
    expect(pendingChanges.at(-1)).toBeNull()
  })

  it('stays silent and clears the mark when a newer request supersedes the change', async () => {
    const { tracker, scripted, pendingChanges, notices, settled } = startTracker()
    scripted.script.getSettingsReceipt = async () => receipt('superseded')

    await tracker.request({ session: SESSION_REF, choice: { modelName: 'gpt-5.5' } })
    await vi.waitFor(() => expect(pendingChanges.at(-1)).toBeNull())

    expect(notices).toEqual([])
    expect(settled).toEqual([])
  })

  it('shows the error and clears the pending mark when the request itself fails', async () => {
    const { tracker, scripted, pendingChanges, notices } = startTracker()
    scripted.script.requestSessionSettings = async () => {
      throw new DesktopBridgeError({ code: 'model_unavailable', message: 'That model is not signed in.' })
    }

    await tracker.request({ session: SESSION_REF, choice: { modelName: 'gpt-5.5' } })

    expect(notices).toEqual(['Could not change the model: That model is not signed in.'])
    expect(pendingChanges.at(-1)).toBeNull()
    expect(scripted.callsTo('getSettingsReceipt')).toHaveLength(0)
  })

  it('stops polling after the give-up time and keeps the pending mark', async () => {
    const { tracker, scripted, pendingChanges } = startTracker()

    await tracker.request({ session: SESSION_REF, choice: { modelName: 'gpt-5.5' } })
    scripted.script.getSettingsReceipt = async () => receipt('pending')
    await new Promise<void>((resolve) => setTimeout(resolve, TIMINGS.giveUpAfterMs + 60))
    const pollCount: number = scripted.callsTo('getSettingsReceipt').length
    await new Promise<void>((resolve) => setTimeout(resolve, 40))

    expect(scripted.callsTo('getSettingsReceipt')).toHaveLength(pollCount)
    expect(pendingChanges.at(-1)).not.toBeNull()
  })

  it('clears a given-up mark when a settings read shows the requested value, and not before', async () => {
    const { tracker, scripted, pendingChanges } = startTracker()
    scripted.script.getSettingsReceipt = async () => receipt('pending')
    await tracker.request({ session: SESSION_REF, choice: { modelName: 'gpt-5.5' } })
    await new Promise<void>((resolve) => setTimeout(resolve, TIMINGS.giveUpAfterMs + 60))

    tracker.reconcile({ session: SESSION_REF, settings: { ...LIVE_SETTINGS, modelName: 'claude-opus-5-5' } })
    expect(pendingChanges.at(-1)).not.toBeNull()
    tracker.reconcile({ session: SESSION_REF, settings: { ...LIVE_SETTINGS, modelName: 'gpt-5.5' } })

    expect(pendingChanges.at(-1)).toBeNull()
  })

  it('WHEN a settings line of the same session id on another node arrives THEN it does not end the pending change', async () => {
    const remoteSessionRef: SessionRef = { nodeId: '0b7e6c52-9f1a-4d4e-8c2b-3a5f6e7d8c90', sessionId: SESSION_ID }
    const { tracker, scripted, pendingChanges } = startTracker()
    scripted.script.getSettingsReceipt = async () => receipt('pending')
    await tracker.request({ session: SESSION_REF, choice: { modelName: 'gpt-5.5' } })
    const line = { modelName: 'gpt-5.5', reasoningLevel: null }
    let appliedCount: number = 0

    await tracker.acknowledgeSettingsLine({ session: remoteSessionRef, line, onApplied: (): void => void (appliedCount += 1) })

    expect(appliedCount).toBe(0)
    expect(pendingChanges.at(-1)).toEqual({ session: SESSION_REF, choice: { modelName: 'gpt-5.5' } })
    tracker.stopTracking()
  })

  it('WHEN the settings line of the pending session arrives THEN the change is acknowledged and cleared', async () => {
    const { tracker, scripted, pendingChanges } = startTracker()
    scripted.script.getSettingsReceipt = async () => receipt('pending')
    await tracker.request({ session: SESSION_REF, choice: { modelName: 'gpt-5.5' } })
    let appliedCount: number = 0

    await tracker.acknowledgeSettingsLine({
      session: SESSION_REF,
      line: { modelName: 'gpt-5.5', reasoningLevel: null },
      onApplied: (): void => void (appliedCount += 1)
    })

    expect(appliedCount).toBe(1)
    expect(pendingChanges.at(-1)).toBeNull()
  })

  it('stops polling when tracking is stopped', async () => {
    const { tracker, scripted } = startTracker()
    scripted.script.getSettingsReceipt = async () => receipt('pending')
    await tracker.request({ session: SESSION_REF, choice: { modelName: 'gpt-5.5' } })
    await vi.waitFor(() => expect(scripted.callsTo('getSettingsReceipt').length).toBeGreaterThan(0))

    tracker.stopTracking()
    const pollCount: number = scripted.callsTo('getSettingsReceipt').length
    await new Promise<void>((resolve) => setTimeout(resolve, 40))

    // A poll in flight when tracking stopped is already counted, and its answer starts no further poll.
    expect(scripted.callsTo('getSettingsReceipt')).toHaveLength(pollCount)
  })

  it('lets the newer request own the pending mark when the older one answers late', async () => {
    const { tracker, scripted, pendingChanges, settled } = startTracker()
    const olderAnswers: ((settingsReceipt: SettingsReceipt) => void)[] = []
    scripted.script.requestSessionSettings = (): Promise<SettingsReceipt> => new Promise((resolve) => olderAnswers.push(resolve))
    const olderRequest: Promise<void> = tracker.request({ session: SESSION_REF, choice: { modelName: 'gpt-5.5' } })
    await vi.waitFor(() => expect(olderAnswers).toHaveLength(1))
    scripted.script.requestSessionSettings = async () => receipt('pending')
    scripted.script.getSettingsReceipt = async () => receipt('pending')
    await tracker.request({ session: SESSION_REF, choice: { modelName: 'claude-sonnet-5-5' } })

    olderAnswers[0](receipt('applied'))
    await olderRequest
    await new Promise<void>((resolve) => setTimeout(resolve, 20))

    expect(settled).toEqual([])
    expect(pendingChanges.at(-1)).toEqual({ session: SESSION_REF, choice: { modelName: 'claude-sonnet-5-5' } })
    tracker.stopTracking()
  })
})
