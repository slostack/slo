// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'
import { LOCAL_NODE_ID, type NodeView, type SessionRef, type SidebarSession } from '../src/shared/contract'
import {
  SessionSidebar,
  type SessionSidebarOptions,
  type SessionSidebarState
} from '../src/renderer/src/sidebar/sessionSidebar'
import { buildLocalNodeView, buildSidebarSession } from './fixtures/scriptedDesktopBridge'

/**
 * 114 §5.5 (replaces the nested tree of 113.a.2.12 §4): the sidebar lists only top-level sessions. A root with
 * sub-agents carries an "N agents" badge that opens its first agent tab. Each row keeps its label, short id,
 * role and orphan tags and status chip. The tree toggle, depth classes and the finished sub-agent filter are gone.
 */

const PRIMARY_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f01'
const HEADLESS_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f02'
const SUB_AGENT_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f03'
const SECOND_CHILD_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f04'
const THIRD_CHILD_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f06'
const ORPHAN_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f05'
const MISSING_PARENT_ID: string = '9f3e1a20-6b7c-4d8e-8a9b-0c1d2e3f4a5b'
const REMOTE_NODE_ID: string = '5e1d3f20-7c4b-4a9e-8f6d-2b1a0c9e8d71'
const REMOTE_PARENT_ID: string = '3c2b1a00-9d8e-4f7a-8b6c-5d4e3f2a1b0c'
const REMOTE_CHILD_ID: string = '3c2b1a00-9d8e-4f7a-8b6c-5d4e3f2a1b0d'
const EARLIER: string = '2026-11-28T09:00:00Z'
const LATER: string = '2026-11-28T11:00:00Z'
/** 114.b.S2: the render instant; every fixture time above is inside its 40-day window. */
const SIDEBAR_NOW_MS: number = Date.parse('2026-12-04T12:00:00Z')
/** 41 days before {@link SIDEBAR_NOW_MS}: outside the window. */
const QUIET: string = '2026-10-24T12:00:00Z'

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
    onRestoreHidden: (input: { readonly sessionId: string }): void => {
      reported.push({ action: 'restore', input })
    },
    onToggleHidden: (): void => {
      reported.push({ action: 'toggle-hidden' })
    },
    onNewSession: (): void => {
      reported.push({ action: 'new-session' })
    },
    onOpenProviders: (): void => {
      reported.push({ action: 'providers' })
    },
    onAddNode: (): void => {
      reported.push({ action: 'add-node' })
    },
    onOpenSettings: (): void => {
      reported.push({ action: 'settings' })
    },
    onOpenUserSkills: (): void => {
      reported.push({ action: 'user-skills' })
    },
    onConnectNode: (): void => undefined,
    onDisconnectNode: (): void => undefined,
    onRemoveNode: (): void => undefined,
    onResizeEnd: (): void => undefined,
    onOpenAgents: (input: SessionRef): void => {
      reported.push({ action: 'open-agents', input })
    }
  }
  const sidebar: SessionSidebar = new SessionSidebar(options)
  return { sidebar, element: sidebar.element, reported }
}

function stateWith({
  sessions,
  nodes = [buildLocalNodeView()],
  selectedSession = null
}: {
  readonly sessions: readonly SidebarSession[]
  readonly nodes?: readonly NodeView[]
  readonly selectedSession?: SessionRef | null
}): SessionSidebarState {
  return {
    nodes,
    sessions,
    selectedSession,
    errorMessage: null,
    isStartingSession: false,
    showHidden: false,
    hiddenSessions: [],
    nowMs: SIDEBAR_NOW_MS
  }
}

function remoteNodeView(): NodeView {
  return {
    nodeId: REMOTE_NODE_ID,
    kind: 'ssh',
    label: 'devbox',
    target: 'sid@devbox.example.com:2222',
    state: 'connected',
    failure: null,
    nextAttemptAt: null,
    sessionsReadAt: null
  }
}

/** The row button of one session on one node. */
function rowButtonOf({
  element,
  sessionId,
  nodeId = LOCAL_NODE_ID
}: {
  readonly element: HTMLElement
  readonly sessionId: string
  readonly nodeId?: string
}): HTMLButtonElement {
  const button: HTMLButtonElement | null = element.querySelector<HTMLButtonElement>(
    `button[data-control="session"][data-node-id="${nodeId}"][data-session-id="${sessionId}"]`
  )
  if (button === null) throw new Error(`No row for ${sessionId} on ${nodeId}`)
  return button
}

function badgeOf({ element, sessionId }: { readonly element: HTMLElement; readonly sessionId: string }): HTMLButtonElement | null {
  return element.querySelector<HTMLButtonElement>(`button.session-row__badge[data-session-id="${sessionId}"]`)
}

/** Every session row (`li`) in DOM order. */
function sessionRowsOf({ element }: { readonly element: HTMLElement }): HTMLElement[] {
  return [...element.querySelectorAll<HTMLElement>('li.session-row')]
}

function rowOf({
  element,
  sessionId,
  nodeId = LOCAL_NODE_ID
}: {
  readonly element: HTMLElement
  readonly sessionId: string
  readonly nodeId?: string
}): HTMLElement {
  return rowButtonOf({ element, sessionId, nodeId }).closest<HTMLElement>('li.session-row') as HTMLElement
}

function labelOf({ row }: { readonly row: HTMLElement }): string | null {
  return row.querySelector('.session__title')?.textContent ?? null
}

function tagTextsOf({ row }: { readonly row: HTMLElement }): string[] {
  return [...row.querySelectorAll<HTMLElement>('.session__tag')].map((tag: HTMLElement): string => tag.textContent ?? '')
}

describe('SessionSidebar roots with an agent badge (114 §5.5)', () => {
  const workflow: readonly SidebarSession[] = [
    buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Refactor auth flow', availability: 'live', activity: 'working' }),
    buildSidebarSession({
      sessionId: HEADLESS_ID,
      label: 'orchestrator',
      availability: 'headless',
      activity: 'idle',
      parentSessionId: PRIMARY_ID,
      sessionRole: 'headless'
    }),
    buildSidebarSession({
      sessionId: SUB_AGENT_ID,
      label: 'reviewer',
      availability: 'stopped',
      parentSessionId: HEADLESS_ID,
      sessionRole: 'sub_agent'
    }),
    buildSidebarSession({
      sessionId: SECOND_CHILD_ID,
      label: 'implementer',
      availability: 'headless',
      activity: 'working',
      parentSessionId: HEADLESS_ID,
      sessionRole: 'sub_agent'
    })
  ]

  it('WHEN a primary has a headless run with sub-agents THEN only the primary has a row, with a badge counting every descendant', () => {
    const { sidebar, element } = mountSidebar()

    sidebar.render(stateWith({ sessions: workflow }))

    expect(sessionRowsOf({ element }).map((row: HTMLElement): string | null => labelOf({ row }))).toEqual(['Refactor auth flow'])
    expect(badgeOf({ element, sessionId: PRIMARY_ID })?.textContent).toContain('3 agents')
    expect(badgeOf({ element, sessionId: PRIMARY_ID })?.classList.contains('has-running')).toBe(true)
  })

  it('WHEN a root has one sub-agent THEN the badge says 1 agent, and a root without any has no badge', () => {
    const { sidebar, element } = mountSidebar()
    sidebar.render(
      stateWith({
        sessions: [
          buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Parent', availability: 'stopped' }),
          buildSidebarSession({ sessionId: SUB_AGENT_ID, label: 'Child', availability: 'stopped', parentSessionId: PRIMARY_ID, sessionRole: 'sub_agent' }),
          buildSidebarSession({ sessionId: THIRD_CHILD_ID, label: 'Alone', availability: 'live' })
        ]
      })
    )

    expect(badgeOf({ element, sessionId: PRIMARY_ID })?.textContent).toBe('1 agent')
    expect(badgeOf({ element, sessionId: PRIMARY_ID })?.classList.contains('has-running')).toBe(false)
    expect(badgeOf({ element, sessionId: THIRD_CHILD_ID })).toBeNull()
  })

  it('WHEN the badge is clicked THEN the sidebar asks to open the agents of that root and does not select the row', () => {
    const { sidebar, element, reported } = mountSidebar()
    sidebar.render(stateWith({ sessions: workflow }))

    badgeOf({ element, sessionId: PRIMARY_ID })?.click()

    expect(reported).toEqual([{ action: 'open-agents', input: { nodeId: LOCAL_NODE_ID, sessionId: PRIMARY_ID } }])
  })

  it('WHEN a row is clicked THEN the sidebar reports that root', () => {
    const { sidebar, element, reported } = mountSidebar()
    sidebar.render(stateWith({ sessions: workflow }))

    rowButtonOf({ element, sessionId: PRIMARY_ID }).click()

    expect(reported).toEqual([{ action: 'select', input: { nodeId: LOCAL_NODE_ID, sessionId: PRIMARY_ID } }])
  })

  it('WHEN a row is drawn THEN it keeps its label, short id and status chip, and is marked when selected', () => {
    const { sidebar, element } = mountSidebar()

    sidebar.render(stateWith({ sessions: workflow, selectedSession: { nodeId: LOCAL_NODE_ID, sessionId: PRIMARY_ID } }))

    const button: HTMLButtonElement = rowButtonOf({ element, sessionId: PRIMARY_ID })
    expect(button.querySelector('.session__id')?.textContent).toBe(PRIMARY_ID.slice(0, 8))
    expect(button.querySelector('.session__state')?.textContent).toBe('live · working')
    expect(button.getAttribute('aria-current')).toBe('true')
  })

  it('WHEN a session names a parent that is not listed THEN it is a root with a muted parent hint and its role tag', () => {
    const { sidebar, element } = mountSidebar()

    sidebar.render(
      stateWith({
        sessions: [
          buildSidebarSession({ sessionId: ORPHAN_ID, label: 'Orphan', availability: 'stopped', parentSessionId: MISSING_PARENT_ID, sessionRole: 'sub_agent' })
        ]
      })
    )

    expect(tagTextsOf({ row: rowOf({ element, sessionId: ORPHAN_ID }) })).toEqual(['sub-agent', `parent ${MISSING_PARENT_ID.slice(0, 8)}`])
  })

  it('WHEN the sidebar is drawn THEN no tree toggle, depth class or finished sub-agent filter exists', () => {
    const { sidebar, element } = mountSidebar()

    sidebar.render(stateWith({ sessions: workflow }))

    expect(element.querySelector('.tree-toggle')).toBeNull()
    expect(element.querySelector('[class*="session-row--depth-"]')).toBeNull()
    expect(element.querySelector('[data-control="toggle-finished-sub-agents"]')).toBeNull()
  })

  it('WHEN the helper sends no parent or role fields THEN every session is a flat root with no badge', () => {
    const { sidebar, element } = mountSidebar()

    sidebar.render(
      stateWith({
        sessions: [
          buildSidebarSession({ sessionId: PRIMARY_ID, label: 'One', availability: 'live' }),
          buildSidebarSession({ sessionId: HEADLESS_ID, label: 'Two', availability: 'stopped' })
        ]
      })
    )

    expect(sessionRowsOf({ element }).map((row: HTMLElement): string | null => labelOf({ row }))).toEqual(['One', 'Two'])
    expect(element.querySelector('.session-row__badge')).toBeNull()
  })

  it('WHEN roots arrive in the order main decided THEN the rows keep it, whatever their updatedAt', () => {
    const { sidebar, element } = mountSidebar()

    sidebar.render(
      stateWith({
        sessions: [
          buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Live older', availability: 'live', updatedAt: EARLIER }),
          buildSidebarSession({ sessionId: HEADLESS_ID, label: 'Stopped newer', availability: 'stopped', updatedAt: LATER })
        ]
      })
    )

    expect(sessionRowsOf({ element }).map((row: HTMLElement): string | null => labelOf({ row }))).toEqual(['Live older', 'Stopped newer'])
  })

  it('WHEN a remote node lists a root with a child THEN its badge counts only that node and reports the remote node id', () => {
    const { sidebar, element, reported } = mountSidebar()
    sidebar.render(
      stateWith({
        nodes: [buildLocalNodeView(), remoteNodeView()],
        sessions: [
          buildSidebarSession({ sessionId: REMOTE_PARENT_ID, label: 'Remote parent', availability: 'live', nodeId: REMOTE_NODE_ID }),
          buildSidebarSession({
            sessionId: REMOTE_CHILD_ID,
            label: 'Remote child',
            availability: 'live',
            nodeId: REMOTE_NODE_ID,
            parentSessionId: REMOTE_PARENT_ID,
            sessionRole: 'sub_agent'
          }),
          buildSidebarSession({ sessionId: SUB_AGENT_ID, label: 'Local child of remote id', availability: 'live', parentSessionId: REMOTE_PARENT_ID })
        ]
      })
    )

    badgeOf({ element, sessionId: REMOTE_PARENT_ID })?.click()

    expect(badgeOf({ element, sessionId: REMOTE_PARENT_ID })?.textContent).toBe('1 agent')
    expect(reported).toEqual([{ action: 'open-agents', input: { nodeId: REMOTE_NODE_ID, sessionId: REMOTE_PARENT_ID } }])
  })
})

describe('SessionSidebar 40-day activity window (114.b.S2)', () => {
  it('WHEN a root and its tree have been quiet for over 40 days THEN its row is gone and the node says how many are hidden', () => {
    const { sidebar, element } = mountSidebar()
    sidebar.render(
      stateWith({
        sessions: [
          buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Recent', availability: 'stopped', updatedAt: LATER }),
          buildSidebarSession({ sessionId: HEADLESS_ID, label: 'Quiet', availability: 'stopped', updatedAt: QUIET })
        ]
      })
    )

    expect(sessionRowsOf({ element }).map((row: HTMLElement): string | null => labelOf({ row }))).toEqual(['Recent'])
    expect(element.querySelector('.side-note')?.textContent).toBe('1 older session not shown (no activity in 40 days).')
  })

  it('WHEN a quiet root has a sub-agent updated inside the window THEN the root stays, with its badge', () => {
    const { sidebar, element } = mountSidebar()
    sidebar.render(
      stateWith({
        sessions: [
          buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Quiet parent', availability: 'stopped', updatedAt: QUIET }),
          buildSidebarSession({
            sessionId: SUB_AGENT_ID,
            label: 'Recent child',
            availability: 'stopped',
            parentSessionId: PRIMARY_ID,
            sessionRole: 'sub_agent',
            updatedAt: LATER
          })
        ]
      })
    )

    expect(sessionRowsOf({ element }).map((row: HTMLElement): string | null => labelOf({ row }))).toEqual(['Quiet parent'])
    expect(badgeOf({ element, sessionId: PRIMARY_ID })?.textContent).toBe('1 agent')
    expect(element.querySelector('.side-note')).toBeNull()
  })

  it('WHEN a quiet root is selected or still runs THEN it stays', () => {
    const { sidebar, element } = mountSidebar()
    sidebar.render(
      stateWith({
        sessions: [
          buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Quiet selected', availability: 'stopped', updatedAt: QUIET }),
          buildSidebarSession({ sessionId: HEADLESS_ID, label: 'Quiet running', availability: 'live', updatedAt: QUIET }),
          buildSidebarSession({ sessionId: ORPHAN_ID, label: 'Quiet stopped', availability: 'stopped', updatedAt: QUIET })
        ],
        selectedSession: { nodeId: LOCAL_NODE_ID, sessionId: PRIMARY_ID }
      })
    )

    expect(sessionRowsOf({ element }).map((row: HTMLElement): string | null => labelOf({ row }))).toEqual(['Quiet selected', 'Quiet running'])
    expect(element.querySelector('.side-note')?.textContent).toBe('1 older session not shown (no activity in 40 days).')
  })
})
