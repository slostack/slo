// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  DesktopBridgeError,
  LOCAL_NODE_ID,
  type HistoryEventView,
  type HistoryFollowUpdate,
  type ModelOption,
  type NodeView,
  type PromptReceipt,
  type SidebarSession
} from '../src/shared/contract'
import { REMOTE_STOPPED_REASON } from '../src/renderer/src/app/composerAvailability'
import {
  buildLocalNodeView,
  buildSidebarSession,
  chatHeadingText,
  composerReasonText,
  composerTextarea,
  createScriptedBridge,
  mountDesktopApp,
  pressEnterWithDraft,
  type MountedDesktopApp,
  type ScriptedDesktopBridge
} from './fixtures/scriptedDesktopBridge'

/**
 * 113.a.2.9 §7 with the scripted bridge: a remote node's sessions are read, followed and answered
 * like local ones, the composer and Resume follow §7.3, a node drop and return follow §7.4, and two
 * sessions with the same id on two nodes stay apart (A21 to A24).
 */

const LOCAL_LIVE_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f41'
const REMOTE_NODE_ID: string = '0b7e6c52-9f1a-4d4e-8c2b-3a5f6e7d8c90'
const REMOTE_LIVE_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f42'
const REMOTE_STOPPED_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f43'
const SHARED_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f44'
const CLIENT_MESSAGE_ID = '5d1f0c2e-8a7b-4e3d-9c1a-2b3c4d5e6f72' as const
const DRAFT: string = 'List the files here'
const ANSWER: string = 'Here are the files.'
const NODE_NOT_CONNECTED_TEXT: string = 'This node is not connected.'
const ADDED_NODE_ID: string = '0b7e6c52-9f1a-4d4e-8c2b-3a5f6e7d8c90'

let mounted: MountedDesktopApp | null = null

beforeEach(() => {
  vi.spyOn(globalThis.crypto, 'randomUUID').mockReturnValue(CLIENT_MESSAGE_ID)
})

afterEach(() => {
  mounted?.dispose()
  mounted = null
  vi.restoreAllMocks()
})

function remoteNodeView({
  state = 'connected',
  failure = null
}: {
  readonly state?: NodeView['state']
  readonly failure?: NodeView['failure']
}): NodeView {
  return {
    nodeId: REMOTE_NODE_ID,
    kind: 'ssh',
    label: 'devbox',
    target: 'sid@devbox.example.com:2222',
    state,
    failure,
    nextAttemptAt: null,
    sessionsReadAt: null
  }
}

function remoteSession({
  sessionId,
  label,
  availability
}: {
  readonly sessionId: string
  readonly label: string
  readonly availability: SidebarSession['availability']
}): SidebarSession {
  return buildSidebarSession({ sessionId, label, availability, nodeId: REMOTE_NODE_ID })
}

/** Mounts the real app over a scripted bridge that lists the given nodes and sessions. */
function mountWith({
  sessions,
  nodes = [buildLocalNodeView(), remoteNodeView({})]
}: {
  readonly sessions: SidebarSession[]
  readonly nodes?: NodeView[]
}): { readonly scripted: ScriptedDesktopBridge; readonly root: HTMLElement } {
  const scripted: ScriptedDesktopBridge = createScriptedBridge({ sessions })
  scripted.script.nodes = nodes
  mounted = mountDesktopApp({ bridge: scripted.bridge })
  return { scripted, root: mounted.root }
}

function rowOf({
  root,
  nodeId,
  sessionId
}: {
  readonly root: HTMLElement
  readonly nodeId: string
  readonly sessionId: string
}): HTMLButtonElement | null {
  return root.querySelector<HTMLButtonElement>(
    `button[data-control="session"][data-node-id="${nodeId}"][data-session-id="${sessionId}"]`
  )
}

async function selectRow({
  root,
  nodeId,
  sessionId
}: {
  readonly root: HTMLElement
  readonly nodeId: string
  readonly sessionId: string
}): Promise<void> {
  await vi.waitFor(() => expect(rowOf({ root, nodeId, sessionId })).not.toBeNull())
  rowOf({ root, nodeId, sessionId })!.click()
}

function resumeButtonOf(root: HTMLElement): HTMLButtonElement | undefined {
  return [...root.querySelectorAll<HTMLButtonElement>('.chat-actions button')].find(
    (button: HTMLButtonElement): boolean => button.textContent === 'Resume'
  )
}

function historyEvent(overrides: Partial<HistoryEventView>): HistoryEventView {
  return {
    eventId: 'event-1',
    sequence: 1,
    turnId: null,
    iteration: 0,
    kind: 'user_message',
    recordedAt: '2026-11-28T10:00:00Z',
    text: null,
    deltaKind: null,
    blockId: null,
    toolName: null,
    toolCallId: null,
    toolInputPreview: null,
    toolOutput: null,
    errorMessage: null,
    channelMessageId: null,
    resultText: null,
    commandStatus: null,
    restoreDraft: null,
    previousModelName: null,
    previousReasoningLevel: null,
    modelName: null,
    reasoningLevel: null,
    ...overrides
  }
}

function eventsUpdate(events: HistoryEventView[]): HistoryFollowUpdate {
  return {
    kind: 'history_events',
    page: { sessionId: REMOTE_LIVE_ID, events, lastSequence: events.length + 1, revision: 'rev-1', earlierOmitted: false },
    error: null
  }
}

describe('DesktopApp remote sessions (113.a.2.9 §7, A21)', () => {
  it('WHEN a remote session is selected THEN its history is read and followed with its node id, and the saved selection is not changed', async () => {
    const { scripted, root } = mountWith({
      sessions: [
        buildSidebarSession({ sessionId: LOCAL_LIVE_ID, label: 'Local work', availability: 'live' }),
        remoteSession({ sessionId: REMOTE_LIVE_ID, label: 'Remote work', availability: 'live' })
      ]
    })

    await selectRow({ root, nodeId: REMOTE_NODE_ID, sessionId: REMOTE_LIVE_ID })

    await vi.waitFor(() => expect(scripted.callsTo('followSessionHistory')).toHaveLength(1))
    expect(scripted.callsTo('readSessionHistory').at(-1)?.input).toEqual({
      sessionId: REMOTE_LIVE_ID,
      nodeId: REMOTE_NODE_ID,
      afterSequence: 0
    })
    expect(scripted.callsTo('followSessionHistory')[0].input).toMatchObject({
      sessionId: REMOTE_LIVE_ID,
      nodeId: REMOTE_NODE_ID,
      afterSequence: 0
    })
    expect(scripted.callsTo('savePreferences')).toEqual([])
  })

  it('WHEN a prompt is sent to a live remote session THEN sendPrompt carries its node id and the answer shows in the chat', async () => {
    const { scripted, root } = mountWith({
      sessions: [remoteSession({ sessionId: REMOTE_LIVE_ID, label: 'Remote work', availability: 'live' })]
    })
    await selectRow({ root, nodeId: REMOTE_NODE_ID, sessionId: REMOTE_LIVE_ID })
    await vi.waitFor(() => expect(composerTextarea(root).disabled).toBe(false))

    pressEnterWithDraft({ root, text: DRAFT })

    await vi.waitFor(() => expect(scripted.callsTo('sendPrompt')).toHaveLength(1))
    expect(scripted.callsTo('sendPrompt')[0].input).toMatchObject({ sessionId: REMOTE_LIVE_ID, nodeId: REMOTE_NODE_ID })
    await vi.waitFor(() => expect(scripted.openFollowCount()).toBe(1))
    scripted.emitFollowUpdate(
      eventsUpdate([
        historyEvent({ eventId: 'event-answer', sequence: 2, turnId: 'turn-1', kind: 'assistant_message', text: ANSWER })
      ])
    )
    await vi.waitFor(() => expect(root.querySelector('.turn--slo')?.textContent).toContain(ANSWER))
  })

  it('WHEN the model chip of a live remote session changes THEN the request carries the remote node id', async () => {
    const { scripted, root } = mountWith({
      sessions: [remoteSession({ sessionId: REMOTE_LIVE_ID, label: 'Remote work', availability: 'live' })]
    })
    scripted.script.models = [MODEL_GPT]
    await selectRow({ root, nodeId: REMOTE_NODE_ID, sessionId: REMOTE_LIVE_ID })
    await vi.waitFor(() => expect(root.querySelector('[data-chip="model"]')).not.toBeNull())

    root.querySelector<HTMLButtonElement>('[data-chip="model"]')!.click()
    await vi.waitFor(() => expect(root.querySelector('[data-model-name="gpt-5.5"]')).not.toBeNull())
    root.querySelector<HTMLElement>('[data-model-name="gpt-5.5"]')!.click()

    await vi.waitFor(() => expect(scripted.callsTo('requestSessionSettings')).toHaveLength(1))
    expect(scripted.callsTo('requestSessionSettings')[0].input).toMatchObject({
      sessionId: REMOTE_LIVE_ID,
      nodeId: REMOTE_NODE_ID,
      modelName: 'gpt-5.5'
    })
    expect(scripted.callsTo('listModels').at(-1)?.input).toEqual({ nodeId: REMOTE_NODE_ID })
  })

  it('WHEN a stopped remote session is selected THEN its model chip is disabled with the composer\'s reason and opens no menu', async () => {
    const { scripted, root } = mountWith({
      sessions: [remoteSession({ sessionId: REMOTE_STOPPED_ID, label: 'Stopped remote', availability: 'stopped' })]
    })
    scripted.script.models = [MODEL_GPT]
    await selectRow({ root, nodeId: REMOTE_NODE_ID, sessionId: REMOTE_STOPPED_ID })
    await vi.waitFor(() => expect(root.querySelector<HTMLButtonElement>('[data-chip="model"]')?.textContent).toContain('claude-opus-5-5'))

    const modelChip: HTMLButtonElement = root.querySelector<HTMLButtonElement>('[data-chip="model"]')!
    modelChip.click()

    expect(modelChip.disabled).toBe(true)
    expect(modelChip.title).toBe(REMOTE_STOPPED_REASON)
    expect(root.querySelector('.settings-menu')).toBeNull()
    expect(scripted.callsTo('listModels')).toEqual([])
    expect(scripted.callsTo('resumeSession')).toEqual([])
  })

  it('WHEN the node of a live remote session drops THEN its chips are disabled with the composer\'s reason', async () => {
    const { scripted, root } = mountWith({
      sessions: [remoteSession({ sessionId: REMOTE_LIVE_ID, label: 'Remote work', availability: 'live' })]
    })
    await selectRow({ root, nodeId: REMOTE_NODE_ID, sessionId: REMOTE_LIVE_ID })
    await vi.waitFor(() => expect(root.querySelector<HTMLButtonElement>('[data-chip="model"]')?.disabled).toBe(false))

    scripted.emitNodeStatus(remoteNodeView({ state: 'disconnected' }))

    await vi.waitFor(() => expect(root.querySelector<HTMLButtonElement>('[data-chip="model"]')?.disabled).toBe(true))
    expect(root.querySelector<HTMLButtonElement>('[data-chip="model"]')?.title).toBe(NODE_NOT_CONNECTED_TEXT)
    expect(root.querySelector<HTMLButtonElement>('[data-chip="reasoning"]')?.disabled).toBe(true)
  })
})

describe('DesktopApp same session id on two nodes (113.a.2.9 §7.5, A22)', () => {
  it('WHEN two nodes list the same session id THEN each keeps its own transcript and only the selected row is marked', async () => {
    const { root } = mountWith({
      sessions: [
        buildSidebarSession({ sessionId: SHARED_ID, label: 'Shared local', availability: 'live' }),
        remoteSession({ sessionId: SHARED_ID, label: 'Shared remote', availability: 'live' })
      ]
    })
    await selectRow({ root, nodeId: LOCAL_NODE_ID, sessionId: SHARED_ID })
    await vi.waitFor(() => expect(composerTextarea(root).disabled).toBe(false))
    pressEnterWithDraft({ root, text: 'local draft' })
    await vi.waitFor(() => expect(root.querySelector('.turn--user .bubble')?.textContent).toBe('local draft'))

    await selectRow({ root, nodeId: REMOTE_NODE_ID, sessionId: SHARED_ID })

    await vi.waitFor(() => expect(chatHeadingText(root)).toBe('Shared remote'))
    expect(root.querySelector('.turn--user .bubble')).toBeNull()
    const marked: HTMLElement[] = [...root.querySelectorAll<HTMLElement>('button[aria-current="true"]')]
    expect(marked).toHaveLength(1)
    expect(marked[0].dataset.nodeId).toBe(REMOTE_NODE_ID)

    await selectRow({ root, nodeId: LOCAL_NODE_ID, sessionId: SHARED_ID })
    await vi.waitFor(() => expect(root.querySelector('.turn--user .bubble')?.textContent).toBe('local draft'))
  })
})

describe('DesktopApp composer for remote sessions (113.a.2.9 §7.3, A23)', () => {
  it('WHEN the selected remote session is stopped THEN the composer says why and no Resume button is offered', async () => {
    const { scripted, root } = mountWith({
      sessions: [remoteSession({ sessionId: REMOTE_STOPPED_ID, label: 'Stopped remote', availability: 'stopped' })]
    })

    await selectRow({ root, nodeId: REMOTE_NODE_ID, sessionId: REMOTE_STOPPED_ID })

    await vi.waitFor(() => expect(composerReasonText(root)).toBe(REMOTE_STOPPED_REASON))
    expect(composerTextarea(root).disabled).toBe(true)
    expect(resumeButtonOf(root)?.hidden).toBe(true)
    expect(scripted.callsTo('resumeSession')).toEqual([])
  })

  it('WHEN the selected remote session is live and its node is connected THEN the composer is enabled with no reason', async () => {
    const { root } = mountWith({
      sessions: [remoteSession({ sessionId: REMOTE_LIVE_ID, label: 'Remote work', availability: 'live' })]
    })

    await selectRow({ root, nodeId: REMOTE_NODE_ID, sessionId: REMOTE_LIVE_ID })

    await vi.waitFor(() => expect(composerTextarea(root).disabled).toBe(false))
    expect(composerReasonText(root)).toBe('')
  })

  it('WHEN the local helper goes offline while a remote live session is open THEN the composer stays enabled and the remote follow is kept', async () => {
    const { scripted, root } = mountWith({
      sessions: [remoteSession({ sessionId: REMOTE_LIVE_ID, label: 'Remote work', availability: 'live' })]
    })
    await selectRow({ root, nodeId: REMOTE_NODE_ID, sessionId: REMOTE_LIVE_ID })
    await vi.waitFor(() => expect(scripted.openFollowCount()).toBe(1))

    scripted.emitHelperStatus('offline')

    await vi.waitFor(() => expect(root.querySelector<HTMLElement>('.helper-banner')?.hidden).toBe(false))
    expect(composerTextarea(root).disabled).toBe(false)
    expect(scripted.openFollowCount()).toBe(1)
  })
})

describe('DesktopApp node drop and return (113.a.2.9 §7.4, A24)', () => {
  it('WHEN the selected remote node drops THEN the follow is released and the composer says the node is not connected', async () => {
    const { scripted, root } = mountWith({
      sessions: [remoteSession({ sessionId: REMOTE_LIVE_ID, label: 'Remote work', availability: 'live' })]
    })
    await selectRow({ root, nodeId: REMOTE_NODE_ID, sessionId: REMOTE_LIVE_ID })
    await vi.waitFor(() => expect(scripted.openFollowCount()).toBe(1))

    scripted.emitNodeStatus(remoteNodeView({ state: 'failed', failure: { kind: 'connection_lost', message: 'The connection to the node was lost.', detail: null, willRetry: true } }))

    await vi.waitFor(() => expect(scripted.openFollowCount()).toBe(0))
    expect(composerReasonText(root)).toBe(NODE_NOT_CONNECTED_TEXT)
    expect(composerTextarea(root).disabled).toBe(true)
  })

  it('WHEN the selected remote node returns THEN the app follows again and settles that node\'s unknown prompt by receipt', async () => {
    const { scripted, root } = mountWith({
      sessions: [remoteSession({ sessionId: REMOTE_LIVE_ID, label: 'Remote work', availability: 'live' })]
    })
    scripted.script.sendPrompt = async (): Promise<never> => {
      throw new DesktopBridgeError({ code: 'node_not_connected', message: 'This node is not connected.' })
    }
    await selectRow({ root, nodeId: REMOTE_NODE_ID, sessionId: REMOTE_LIVE_ID })
    await vi.waitFor(() => expect(composerTextarea(root).disabled).toBe(false))
    pressEnterWithDraft({ root, text: DRAFT })
    await vi.waitFor(() => expect(root.querySelector('[data-state="unknown"]')).not.toBeNull())
    scripted.emitNodeStatus(remoteNodeView({ state: 'failed', failure: { kind: 'connection_lost', message: 'The connection to the node was lost.', detail: null, willRetry: true } }))
    await vi.waitFor(() => expect(scripted.openFollowCount()).toBe(0))
    scripted.script.getPromptReceipt = async (): Promise<PromptReceipt> => ({
      clientMessageId: CLIENT_MESSAGE_ID,
      sessionId: REMOTE_LIVE_ID,
      state: 'accepted',
      messageIndex: 1,
      cancelReason: null
    })
    expect(scripted.callsTo('getPromptReceipt')).toEqual([])
    const followsBeforeReturn: number = scripted.callsTo('followSessionHistory').length

    scripted.emitNodeStatus(remoteNodeView({ state: 'connected' }))

    await vi.waitFor(() => expect(scripted.openFollowCount()).toBe(1))
    expect(scripted.callsTo('followSessionHistory')).toHaveLength(followsBeforeReturn + 1)
    expect(scripted.callsTo('followSessionHistory').at(-1)?.input).toMatchObject({ sessionId: REMOTE_LIVE_ID, nodeId: REMOTE_NODE_ID })
    await vi.waitFor(() => expect(root.querySelector('[data-state="accepted"]')).not.toBeNull())
    expect(scripted.callsTo('getPromptReceipt').map((call) => call.input)).toEqual([
      { clientMessageId: CLIENT_MESSAGE_ID, nodeId: REMOTE_NODE_ID }
    ])
  })

  it('WHEN a remote node that is not selected returns THEN the selected local session keeps its follow and nothing is asked of the node', async () => {
    const { scripted, root } = mountWith({
      sessions: [
        buildSidebarSession({ sessionId: LOCAL_LIVE_ID, label: 'Local work', availability: 'live' }),
        remoteSession({ sessionId: REMOTE_LIVE_ID, label: 'Remote work', availability: 'live' })
      ]
    })
    await selectRow({ root, nodeId: LOCAL_NODE_ID, sessionId: LOCAL_LIVE_ID })
    await vi.waitFor(() => expect(scripted.openFollowCount()).toBe(1))
    const followsBefore: number = scripted.callsTo('followSessionHistory').length
    const listsBefore: number = scripted.callsTo('listSessions').length

    scripted.emitNodeStatus(remoteNodeView({ state: 'failed', failure: { kind: 'unreachable', message: 'Could not reach the node. Check the host, port and network.', detail: null, willRetry: true } }))
    scripted.emitNodeStatus(remoteNodeView({ state: 'connected' }))

    await vi.waitFor(() => expect(scripted.callsTo('listSessions').length).toBeGreaterThanOrEqual(listsBefore + 2))
    expect(scripted.callsTo('followSessionHistory')).toHaveLength(followsBefore)
    expect(scripted.openFollowCount()).toBe(1)
    expect(scripted.callsTo('getPromptReceipt')).toEqual([])
  })
})

describe('DesktopApp node status at startup (113.a.2.9 §5.5)', () => {
  it('WHEN a node status arrives while the first node list is being read THEN it shows at once and the older list does not replace it', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({ sessions: [] })
    const connectingNode: NodeView = remoteNodeView({ state: 'connecting' })
    const connectedNode: NodeView = remoteNodeView({ state: 'connected' })
    scripted.script.nodes = [buildLocalNodeView(), connectingNode]
    const listNodes: () => Promise<NodeView[]> = scripted.bridge.listNodes
    const stateShownDuringFirstRead: (string | null)[] = []
    const stateTextOf = (root: HTMLElement): string | null =>
      root.querySelector(`details.node[data-collapse-key="node:${REMOTE_NODE_ID}"] .node-header__state`)?.textContent ?? null
    // Main answers the first list with the node still connecting, and publishes `connected` before that answer arrives.
    scripted.bridge.listNodes = async (): Promise<NodeView[]> => {
      const listedNodes: NodeView[] = await listNodes()
      if (stateShownDuringFirstRead.length === 0) {
        scripted.script.nodes = [buildLocalNodeView(), connectedNode]
        scripted.emitNodeStatus(connectedNode)
        stateShownDuringFirstRead.push(stateTextOf(mounted!.root))
      }
      return listedNodes
    }

    mounted = mountDesktopApp({ bridge: scripted.bridge })

    await vi.waitFor(() => expect(scripted.callsTo('listNodes').length).toBeGreaterThanOrEqual(2))
    // The app subscribed before it asked for the list, so the status was not lost.
    expect(stateShownDuringFirstRead).toEqual(['No sessions'])
    await vi.waitFor(() => expect(stateTextOf(mounted!.root)).toBe('No sessions'))
    expect(mounted.root.querySelector('details.node[data-collapse-key="node:local"]')).not.toBeNull()
  })
})

describe('DesktopApp node actions in Settings › Remote nodes (113.a.2.9 §7.1, §7.2, §8)', () => {
  it('WHEN Add remote node is used with a valid form THEN addRemoteNode gets the trimmed input and the panel closes with the node shown as connecting', async () => {
    const { scripted, root } = mountWith({ sessions: [], nodes: [buildLocalNodeView()] })
    await vi.waitFor(() => expect(scripted.callsTo('listNodes').length).toBeGreaterThan(0))
    const remoteSection: HTMLElement = await openRemoteNodes({ root })

    remoteSection.querySelector<HTMLButtonElement>('button[data-remote-action="add"]')!.click()
    const dialog: HTMLElement = remoteSection.querySelector<HTMLElement>('.add-node')!
    expect(dialog.hidden).toBe(false)
    fieldInput({ root, labelText: 'Name' }).value = 'devbox'
    fieldInput({ root, labelText: 'Host' }).value = 'devbox.example.com'
    submitButtonOf(dialog).click()

    await vi.waitFor(() => expect(scripted.callsTo('addRemoteNode')).toHaveLength(1))
    expect(scripted.callsTo('addRemoteNode')[0].input).toEqual({
      label: 'devbox',
      sshHost: 'devbox.example.com',
      sshPort: null,
      sshUser: null,
      identityFile: null,
      sloPath: null
    })
    await vi.waitFor(() => expect(dialog.hidden).toBe(true))
    expect(remoteNodeHeaderOf({ element: remoteSection, nodeId: ADDED_NODE_ID }).querySelector('.node-header__state')?.textContent).toBe('connecting…')
    const section: HTMLElement = root.querySelector<HTMLElement>(`details.node[data-collapse-key="node:${ADDED_NODE_ID}"]`)!
    expect(section.querySelector('.node-header__state')?.textContent).toBe('connecting…')
  })

  it('WHEN the helper refuses the node as already listed THEN the panel shows the refusal and stays open', async () => {
    const { scripted, root } = mountWith({ sessions: [], nodes: [buildLocalNodeView()] })
    scripted.script.addRemoteNode = async (): Promise<NodeView> => {
      throw new DesktopBridgeError({ code: 'node_already_added', message: 'This node is already in the list.' })
    }
    await vi.waitFor(() => expect(scripted.callsTo('listNodes').length).toBeGreaterThan(0))
    const remoteSection: HTMLElement = await openRemoteNodes({ root })
    remoteSection.querySelector<HTMLButtonElement>('button[data-remote-action="add"]')!.click()
    const dialog: HTMLElement = remoteSection.querySelector<HTMLElement>('.add-node')!
    fieldInput({ root, labelText: 'Host' }).value = 'devbox.example.com'

    submitButtonOf(dialog).click()

    await vi.waitFor(() => expect(dialog.querySelector('.add-node__form-error')?.textContent).toBe('This node is already in the list.'))
    expect(dialog.hidden).toBe(false)
  })

  it('WHEN the remote nodes are listed THEN each offers the actions of its state and the local node is not listed', async () => {
    const disconnectedGpuId: string = '9a4c2e7b-1d3f-4b8a-a5e6-7c8d9e0f1a2b'
    const { root } = mountWith({
      sessions: [],
      nodes: [
        buildLocalNodeView(),
        remoteNodeView({}),
        { ...remoteNodeView({ state: 'disconnected' }), nodeId: disconnectedGpuId, label: 'gpu-box' }
      ]
    })
    await vi.waitFor(() => expect(root.querySelector(`details.node[data-collapse-key="node:${disconnectedGpuId}"]`)).not.toBeNull())

    const remoteSection: HTMLElement = await openRemoteNodes({ root })

    const actionLabelsOf = (nodeId: string): string[] =>
      [...remoteNodeHeaderOf({ element: remoteSection, nodeId }).querySelectorAll<HTMLButtonElement>('button[data-control]')].map(
        (button: HTMLButtonElement): string => button.textContent ?? ''
      )
    expect(actionLabelsOf(REMOTE_NODE_ID)).toEqual(['Disconnect', 'Remove'])
    expect(actionLabelsOf(disconnectedGpuId)).toEqual(['Connect', 'Remove'])
    expect(remoteSection.querySelectorAll('.node-header')).toHaveLength(2)
  })

  it('WHEN Disconnect is pressed on a connected node and Retry on a failed one THEN each action names its node', async () => {
    const failedGpuId: string = '9a4c2e7b-1d3f-4b8a-a5e6-7c8d9e0f1a2b'
    const { scripted, root } = mountWith({
      sessions: [],
      nodes: [
        buildLocalNodeView(),
        remoteNodeView({}),
        { ...remoteNodeView({ state: 'failed', failure: { kind: 'unreachable', message: 'Could not reach the node. Check the host, port and network.', detail: null, willRetry: false } }), nodeId: failedGpuId, label: 'gpu-box' }
      ]
    })
    await vi.waitFor(() => expect(root.querySelector(`details.node[data-collapse-key="node:${failedGpuId}"]`)).not.toBeNull())
    const remoteSection: HTMLElement = await openRemoteNodes({ root })

    remoteSection.querySelector<HTMLButtonElement>(`button[data-control="node-disconnect"][data-node-id="${REMOTE_NODE_ID}"]`)!.click()
    remoteSection.querySelector<HTMLButtonElement>(`button[data-control="node-connect"][data-node-id="${failedGpuId}"]`)!.click()

    await vi.waitFor(() => expect(scripted.callsTo('connectRemoteNode')).toHaveLength(1))
    expect(scripted.callsTo('disconnectRemoteNode').map((call) => call.input)).toEqual([{ nodeId: REMOTE_NODE_ID }])
    expect(scripted.callsTo('connectRemoteNode').map((call) => call.input)).toEqual([{ nodeId: failedGpuId }])
  })

  it('WHEN Connect is refused THEN a toast says why and the node keeps its state', async () => {
    const { scripted, root } = mountWith({ sessions: [], nodes: [buildLocalNodeView(), remoteNodeView({ state: 'disconnected' })] })
    scripted.script.connectRemoteNode = async (): Promise<void> => {
      throw new DesktopBridgeError({ code: 'node_not_connected', message: 'The node did not answer.' })
    }
    await vi.waitFor(() => expect(root.querySelector(`details.node[data-collapse-key="node:${REMOTE_NODE_ID}"]`)).not.toBeNull())
    const remoteSection: HTMLElement = await openRemoteNodes({ root })

    remoteSection.querySelector<HTMLButtonElement>(`button[data-control="node-connect"][data-node-id="${REMOTE_NODE_ID}"]`)!.click()

    await vi.waitFor(() => expect(root.querySelector('.toast')?.textContent).toBe('Could not connect the node: The node did not answer.'))
    expect(remoteNodeHeaderOf({ element: remoteSection, nodeId: REMOTE_NODE_ID }).querySelector('.node-header__state')?.textContent).toBe('disconnected')
  })

  it('WHEN the node of the selected session is removed THEN the chat is empty, the node leaves both lists and the saved selection is not cleared', async () => {
    const { scripted, root } = mountWith({
      sessions: [remoteSession({ sessionId: REMOTE_LIVE_ID, label: 'Remote work', availability: 'live' })]
    })
    await selectRow({ root, nodeId: REMOTE_NODE_ID, sessionId: REMOTE_LIVE_ID })
    await vi.waitFor(() => expect(chatHeadingText(root)).toBe('Remote work'))
    // Main forgets a removed node, so the next node list no longer names it.
    scripted.script.removeRemoteNode = async ({ nodeId }: { readonly nodeId: string }): Promise<void> => {
      scripted.script.nodes = scripted.script.nodes.filter((node: NodeView): boolean => node.nodeId !== nodeId)
    }
    const remoteSection: HTMLElement = await openRemoteNodes({ root })

    remoteSection.querySelector<HTMLButtonElement>(`button[data-control="node-remove"][data-node-id="${REMOTE_NODE_ID}"]`)!.click()

    await vi.waitFor(() => expect(root.querySelector('.chat-empty')?.textContent).toBe('Select a session on the left to read its conversation.'))
    expect(scripted.callsTo('removeRemoteNode').map((call) => call.input)).toEqual([{ nodeId: REMOTE_NODE_ID }])
    expect(scripted.callsTo('savePreferences')).toEqual([])
    expect(root.querySelector(`details.node[data-collapse-key="node:${REMOTE_NODE_ID}"]`)).toBeNull()
    expect(remoteSection.querySelector('.node-header')).toBeNull()
    expect(remoteSection.textContent).toContain('No remote nodes yet.')
  })
})

/** Opens Settings from the sidebar and shows its Remote nodes section. */
async function openRemoteNodes({ root }: { readonly root: HTMLElement }): Promise<HTMLElement> {
  root.querySelector<HTMLButtonElement>('.side-foot button[data-control="settings"]')!.click()
  await vi.waitFor(() => expect(root.querySelector<HTMLElement>('.settings-view')?.hidden).toBe(false))
  root.querySelector<HTMLButtonElement>('button[data-settings-section="remote"]')!.click()
  const remoteSection: HTMLElement = root.querySelector<HTMLElement>('.settings-view section[aria-label="Remote nodes"]')!
  await vi.waitFor(() => expect(remoteSection.hidden).toBe(false))
  return remoteSection
}

/** The header of one remote node in Settings › Remote nodes, found by the node id its actions carry. */
function remoteNodeHeaderOf({ element, nodeId }: { readonly element: HTMLElement; readonly nodeId: string }): HTMLElement {
  const header: HTMLElement | undefined = [...element.querySelectorAll<HTMLElement>('.node-header')].find(
    (candidate: HTMLElement): boolean => candidate.querySelector(`[data-node-id="${nodeId}"]`) !== null
  )
  if (header === undefined) throw new Error(`Settings lists no remote node ${nodeId}`)
  return header
}

const MODEL_GPT: ModelOption = {
  modelName: 'gpt-5.5',
  displayName: 'GPT-5.5',
  provider: 'openai',
  reasoningLevels: ['low', 'medium', 'high'],
  defaultReasoningLevel: 'medium'
}

/** The input whose label has this exact text, as the add-node form labels it. */
function fieldInput({ root, labelText }: { readonly root: HTMLElement; readonly labelText: string }): HTMLInputElement {
  const label: HTMLLabelElement | undefined = [...root.querySelectorAll('label')].find(
    (candidate: HTMLLabelElement): boolean => candidate.textContent === labelText
  )
  if (label === undefined) throw new Error(`No field labelled ${labelText}`)
  const input: HTMLElement | null = root.ownerDocument.getElementById(label.htmlFor)
  if (!(input instanceof HTMLInputElement)) throw new Error(`The field ${labelText} has no input`)
  return input
}

function submitButtonOf(dialog: HTMLElement): HTMLButtonElement {
  const button: HTMLButtonElement | undefined = [...dialog.querySelectorAll<HTMLButtonElement>('button')].find(
    (candidate: HTMLButtonElement): boolean => candidate.type === 'submit'
  )
  if (button === undefined) throw new Error('The add-node dialog has no submit button')
  return button
}
