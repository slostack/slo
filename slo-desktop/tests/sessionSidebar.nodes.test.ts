// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'
import { LOCAL_NODE_ID, type NodeView, type SessionRef, type SidebarSession } from '../src/shared/contract'
import {
  SessionSidebar,
  type SessionSidebarOptions,
  type SessionSidebarState
} from '../src/renderer/src/sidebar/sessionSidebar'
import { buildLocalNodeView, buildSidebarSession } from './fixtures/scriptedDesktopBridge'

/** 113.a.2.9 §7.1 and A18, A19: one section per node, the actions of each state, and the rows of each node. */

/** 114.b.S2: the render instant; the fixture times are inside its 40-day window. */
const SIDEBAR_NOW_MS: number = Date.parse('2026-12-04T12:00:00Z')
const DEVBOX_NODE_ID: string = '5e1d3f20-7c4b-4a9e-8f6d-2b1a0c9e8d71'
const GPU_NODE_ID: string = '9a4c2e7b-1d3f-4b8a-a5e6-7c8d9e0f1a2b'
const SHARED_SESSION_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f61'
const DEVBOX_SESSION_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f62'
const PROJECT_PATH: string = '/work/slo'

/** What the sidebar reported through its options, in the order the user caused it. */
interface ReportedAction {
  readonly action: string
  readonly input?: unknown
}

interface SidebarHarness {
  readonly sidebar: SessionSidebar
  readonly element: HTMLElement
  readonly reported: ReportedAction[]
}

function mountSidebar(): SidebarHarness {
  const reported: ReportedAction[] = []
  const options: SessionSidebarOptions = {
    onSelect: (input: SessionRef): void => {
      reported.push({ action: 'select', input })
    },
    onHide: (input: SessionRef): void => {
      reported.push({ action: 'hide', input })
    },
    onNewSession: (): void => {
      reported.push({ action: 'new-session' })
    },
    onOpenSettings: (): void => {
      reported.push({ action: 'settings' })
    },
    onResizeEnd: (): void => undefined,
    onOpenAgents: (): void => undefined
  }
  const sidebar: SessionSidebar = new SessionSidebar(options)
  return { sidebar, element: sidebar.element, reported }
}

function stateWith({
  nodes,
  sessions = [],
  selectedSession = null,
  isStartingSession = false
}: {
  readonly nodes: readonly NodeView[]
  readonly sessions?: readonly SidebarSession[]
  readonly selectedSession?: SessionRef | null
  readonly isStartingSession?: boolean
}): SessionSidebarState {
  return {
    nodes,
    sessions,
    selectedSession,
    errorMessage: null,
    isStartingSession,
    nowMs: SIDEBAR_NOW_MS
  }
}

function remoteNodeView({
  nodeId,
  label,
  state,
  failure = null
}: {
  readonly nodeId: string
  readonly label: string
  readonly state: NodeView['state']
  readonly failure?: NodeView['failure']
}): NodeView {
  return {
    nodeId,
    kind: 'ssh',
    label,
    target: `sid@${label}.example.com:2222`,
    state,
    failure,
    nextAttemptAt: null,
    sessionsReadAt: null
  }
}

function remoteSession({
  nodeId,
  sessionId,
  availability
}: {
  readonly nodeId: string
  readonly sessionId: string
  readonly availability: SidebarSession['availability']
}): SidebarSession {
  return buildSidebarSession({ sessionId, label: `Work on ${nodeId.slice(0, 4)}`, availability, nodeId })
}

/** The `details.node` section of one node, found by its collapse key. */
function sectionOf({ element, nodeId }: { readonly element: HTMLElement; readonly nodeId: string }): HTMLElement {
  const section: HTMLElement | null = element.querySelector<HTMLElement>(`details.node[data-collapse-key="node:${nodeId}"]`)
  if (section === null) throw new Error(`No section for node ${nodeId}`)
  return section
}

function sessionButton({
  element,
  nodeId,
  sessionId
}: {
  readonly element: HTMLElement
  readonly nodeId: string
  readonly sessionId: string
}): HTMLButtonElement {
  const button: HTMLButtonElement | null = element.querySelector<HTMLButtonElement>(
    `button[data-control="session"][data-node-id="${nodeId}"][data-session-id="${sessionId}"]`
  )
  if (button === null) throw new Error(`No row for ${sessionId} on ${nodeId}`)
  return button
}

function headerButton({
  element,
  control,
  nodeId
}: {
  readonly element: HTMLElement
  readonly control: string
  readonly nodeId: string
}): HTMLButtonElement | null {
  return element.querySelector<HTMLButtonElement>(`button[data-control="${control}"][data-node-id="${nodeId}"]`)
}

describe('SessionSidebar node sections (113.a.2.9 §7.1, A18)', () => {
  it('WHEN the nodes arrive in list order THEN each node gets its own section in that order', () => {
    const { sidebar, element } = mountSidebar()

    sidebar.render(
      stateWith({
        nodes: [
          buildLocalNodeView(),
          remoteNodeView({ nodeId: DEVBOX_NODE_ID, label: 'devbox', state: 'connected' }),
          remoteNodeView({ nodeId: GPU_NODE_ID, label: 'gpu-box', state: 'disconnected' })
        ]
      })
    )

    const keys: string[] = [...element.querySelectorAll<HTMLElement>('details.node')].map(
      (section: HTMLElement): string => section.dataset.collapseKey ?? ''
    )
    expect(keys).toEqual(['node:local', `node:${DEVBOX_NODE_ID}`, `node:${GPU_NODE_ID}`])
  })

  it('WHEN the local node is not in the list yet THEN the local section still shows as connected', () => {
    const { sidebar, element } = mountSidebar()

    sidebar.render(stateWith({ nodes: [remoteNodeView({ nodeId: DEVBOX_NODE_ID, label: 'devbox', state: 'connected' })] }))

    const localSection: HTMLElement = sectionOf({ element, nodeId: LOCAL_NODE_ID })
    expect(localSection.querySelector('.node__name')?.textContent).toBe('Local')
    expect(localSection.querySelector('.node-header__state')?.textContent).toBe('No sessions')
  })

  it('WHEN a connected remote node lists no sessions THEN its section says so', () => {
    const { sidebar, element } = mountSidebar()

    sidebar.render(
      stateWith({
        nodes: [buildLocalNodeView(), remoteNodeView({ nodeId: DEVBOX_NODE_ID, label: 'devbox', state: 'connected' })]
      })
    )

    expect(sectionOf({ element, nodeId: DEVBOX_NODE_ID }).textContent).toContain('No sessions on this node.')
  })

  it('WHEN a remote node has failed THEN its section shows the failure text and lists no sessions', () => {
    const { sidebar, element } = mountSidebar()
    const failedNode: NodeView = remoteNodeView({
      nodeId: GPU_NODE_ID,
      label: 'gpu-box',
      state: 'failed',
      failure: {
        kind: 'auth_failed',
        message: 'SSH refused the login. Load your key into ssh-agent (ssh-add) or set an identity file, then retry.',
        detail: 'Permission denied (publickey).',
        willRetry: false
      }
    })

    sidebar.render(
      stateWith({
        nodes: [buildLocalNodeView(), failedNode],
        sessions: [remoteSession({ nodeId: GPU_NODE_ID, sessionId: SHARED_SESSION_ID, availability: 'live' })]
      })
    )

    const section: HTMLElement = sectionOf({ element, nodeId: GPU_NODE_ID })
    expect(section.querySelector('.node-header__failure-message')?.textContent).toBe(failedNode.failure?.message)
    expect(section.querySelector('.node-header__failure-detail')?.textContent).toBe('Permission denied (publickey).')
    expect(section.querySelector('button[data-control="session"]')).toBeNull()
  })

  it('WHEN remote nodes are shown THEN their sidebar headers carry no node actions, because Settings › Remote nodes owns them', () => {
    const { sidebar, element } = mountSidebar()

    sidebar.render(
      stateWith({
        nodes: [
          buildLocalNodeView(),
          remoteNodeView({ nodeId: DEVBOX_NODE_ID, label: 'devbox', state: 'connected' }),
          remoteNodeView({ nodeId: GPU_NODE_ID, label: 'gpu-box', state: 'disconnected' })
        ]
      })
    )

    expect(sectionOf({ element, nodeId: DEVBOX_NODE_ID }).querySelector('.node-header__state')?.textContent).toBe('No sessions')
    expect(sectionOf({ element, nodeId: GPU_NODE_ID }).querySelector('.node-header__state')?.textContent).toBe('disconnected')
    expect(element.querySelector('.node-header__actions')).toBeNull()
    expect(headerButton({ element, control: 'node-connect', nodeId: GPU_NODE_ID })).toBeNull()
  })

  it('WHEN a remote node has projects THEN its project groups use node-scoped collapse keys', () => {
    const { sidebar, element } = mountSidebar()

    sidebar.render(
      stateWith({
        nodes: [buildLocalNodeView(), remoteNodeView({ nodeId: DEVBOX_NODE_ID, label: 'devbox', state: 'connected' })],
        sessions: [
          buildSidebarSession({ sessionId: SHARED_SESSION_ID, label: 'Local', availability: 'live' }),
          remoteSession({ nodeId: DEVBOX_NODE_ID, sessionId: DEVBOX_SESSION_ID, availability: 'live' })
        ]
      })
    )

    expect(element.querySelector(`details.project[data-collapse-key="project:${DEVBOX_NODE_ID}:${PROJECT_PATH}"]`)).not.toBeNull()
    expect(element.querySelector(`details.project[data-collapse-key="project:${PROJECT_PATH}"]`)).not.toBeNull()
  })
})

describe('SessionSidebar rows and actions (113.a.2.9 §7.1)', () => {
  it('WHEN a stopped remote row is shown THEN it has no Hide control', () => {
    const { sidebar, element } = mountSidebar()

    sidebar.render(
      stateWith({
        nodes: [buildLocalNodeView(), remoteNodeView({ nodeId: DEVBOX_NODE_ID, label: 'devbox', state: 'connected' })],
        sessions: [remoteSession({ nodeId: DEVBOX_NODE_ID, sessionId: DEVBOX_SESSION_ID, availability: 'stopped' })]
      })
    )

    expect(sectionOf({ element, nodeId: DEVBOX_NODE_ID }).querySelector('button[data-control="hide"]')).toBeNull()
  })

  it('WHEN a stopped local row is shown THEN it has a Hide control', () => {
    const { sidebar, element } = mountSidebar()

    sidebar.render(
      stateWith({
        nodes: [buildLocalNodeView()],
        sessions: [buildSidebarSession({ sessionId: SHARED_SESSION_ID, label: 'Local', availability: 'stopped' })]
      })
    )

    expect(sectionOf({ element, nodeId: LOCAL_NODE_ID }).querySelector('button[data-control="hide"]')).not.toBeNull()
  })

  it('WHEN the same session id runs on two nodes THEN each node shows its own row and only the selected row is marked', () => {
    const { sidebar, element } = mountSidebar()

    sidebar.render(
      stateWith({
        nodes: [buildLocalNodeView(), remoteNodeView({ nodeId: DEVBOX_NODE_ID, label: 'devbox', state: 'connected' })],
        sessions: [
          buildSidebarSession({ sessionId: SHARED_SESSION_ID, label: 'Shared', availability: 'live' }),
          remoteSession({ nodeId: DEVBOX_NODE_ID, sessionId: SHARED_SESSION_ID, availability: 'live' })
        ],
        selectedSession: { nodeId: DEVBOX_NODE_ID, sessionId: SHARED_SESSION_ID }
      })
    )

    const marked: HTMLElement[] = [...element.querySelectorAll<HTMLElement>('button[aria-current="true"]')]
    expect(element.querySelectorAll(`button[data-control="session"][data-session-id="${SHARED_SESSION_ID}"]`)).toHaveLength(2)
    expect(marked).toHaveLength(1)
    expect(marked[0].dataset.nodeId).toBe(DEVBOX_NODE_ID)
  })

  it('WHEN a session row is clicked THEN the sidebar reports the session reference of its node', () => {
    const { sidebar, element, reported } = mountSidebar()
    sidebar.render(
      stateWith({
        nodes: [buildLocalNodeView(), remoteNodeView({ nodeId: DEVBOX_NODE_ID, label: 'devbox', state: 'connected' })],
        sessions: [remoteSession({ nodeId: DEVBOX_NODE_ID, sessionId: DEVBOX_SESSION_ID, availability: 'live' })]
      })
    )

    sessionButton({ element, nodeId: DEVBOX_NODE_ID, sessionId: DEVBOX_SESSION_ID }).click()

    expect(reported).toEqual([{ action: 'select', input: { nodeId: DEVBOX_NODE_ID, sessionId: DEVBOX_SESSION_ID } }])
  })

  it('WHEN Hide is clicked on a local stopped row THEN the sidebar reports the local session reference', () => {
    const { sidebar, element, reported } = mountSidebar()
    sidebar.render(
      stateWith({
        nodes: [buildLocalNodeView()],
        sessions: [buildSidebarSession({ sessionId: SHARED_SESSION_ID, label: 'Local', availability: 'stopped' })]
      })
    )

    element.querySelector<HTMLButtonElement>('button[data-control="hide"]')!.click()

    expect(reported).toEqual([{ action: 'hide', input: { nodeId: LOCAL_NODE_ID, sessionId: SHARED_SESSION_ID } }])
  })

  it('WHEN the sidebar renders THEN the footer holds the Slo wordmark and Settings, its only button', () => {
    const { sidebar, element, reported } = mountSidebar()
    sidebar.render(stateWith({ nodes: [buildLocalNodeView()] }))

    const footerButtons: HTMLButtonElement[] = [...element.querySelectorAll<HTMLButtonElement>('.side-foot button')]
    expect(footerButtons.map((button: HTMLButtonElement): string | undefined => button.dataset.control)).toEqual(['settings'])
    expect(element.querySelector('.side-foot .side-foot__wordmark')?.textContent).toBe('Slo')
    footerButtons[0].click()
    expect(reported).toEqual([{ action: 'settings' }])
  })
})

describe('SessionSidebar New session (113.a.2.4 §6.5)', () => {
  it('WHEN New session is clicked THEN the sidebar asks for a new session', () => {
    const { sidebar, element, reported } = mountSidebar()
    sidebar.render(stateWith({ nodes: [buildLocalNodeView()] }))

    element.querySelector<HTMLButtonElement>('.side-top button[data-control="new-session"]')!.click()

    expect(reported).toEqual([{ action: 'new-session' }])
  })

  it('WHEN a session is starting THEN New session reads Starting… and is disabled until the start settles', () => {
    const { sidebar, element } = mountSidebar()
    const newSessionButton = (): HTMLButtonElement => element.querySelector<HTMLButtonElement>('button[data-control="new-session"]')!

    sidebar.render(stateWith({ nodes: [buildLocalNodeView()], isStartingSession: true }))
    expect(newSessionButton().textContent).toBe('Starting…')
    expect(newSessionButton().disabled).toBe(true)

    sidebar.render(stateWith({ nodes: [buildLocalNodeView()], isStartingSession: false }))
    expect(newSessionButton().textContent).toBe('New session')
    expect(newSessionButton().disabled).toBe(false)
  })
})
