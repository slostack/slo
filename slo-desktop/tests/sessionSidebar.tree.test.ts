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
 * 113.a.2.12 §4: nested rows, role and orphan tags, a disclosure toggle on each parent row, and selection of
 * any row. Each row keeps its label, short id and status chip.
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
    onConnectNode: (): void => undefined,
    onDisconnectNode: (): void => undefined,
    onRemoveNode: (): void => undefined,
    onResizeEnd: (): void => undefined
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
    hiddenSessions: []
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

function toggleOf({ element, sessionId }: { readonly element: HTMLElement; readonly sessionId: string }): HTMLButtonElement | null {
  return element.querySelector<HTMLButtonElement>(`button.tree-toggle[data-session-id="${sessionId}"]`)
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

function depthClassOf({ row }: { readonly row: HTMLElement }): string | undefined {
  return [...row.classList].find((className: string): boolean => className.startsWith('session-row--depth-'))
}

function labelOf({ row }: { readonly row: HTMLElement }): string | null {
  return row.querySelector('.session__title')?.textContent ?? null
}

function tagTextsOf({ row }: { readonly row: HTMLElement }): string[] {
  return [...row.querySelectorAll<HTMLElement>('.session__tag')].map((tag: HTMLElement): string => tag.textContent ?? '')
}

describe('SessionSidebar session tree (113.a.2.12 §4)', () => {
  it('WHEN a primary has a headless run and a sub-agent of that run THEN the rows nest in depth order', () => {
    const { sidebar, element } = mountSidebar()

    sidebar.render(
      stateWith({
        sessions: [
          buildSidebarSession({ sessionId: SUB_AGENT_ID, label: 'Sub-agent', availability: 'live', parentSessionId: HEADLESS_ID, sessionRole: 'sub_agent', activity: 'working' }),
          buildSidebarSession({ sessionId: HEADLESS_ID, label: 'Headless run', availability: 'live', parentSessionId: PRIMARY_ID, sessionRole: 'headless', activity: 'working' }),
          buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Primary', availability: 'live' })
        ]
      })
    )

    const rows: HTMLElement[] = sessionRowsOf({ element })
    expect(rows.map((row: HTMLElement): string | undefined => depthClassOf({ row }))).toEqual([
      'session-row--depth-0',
      'session-row--depth-1',
      'session-row--depth-2'
    ])
    expect(rows.map((row: HTMLElement): string | null => labelOf({ row }))).toEqual(['Primary', 'Headless run', 'Sub-agent'])
  })

  it('WHEN a row is drawn THEN it keeps its label, short id and status chip', () => {
    const { sidebar, element } = mountSidebar()

    sidebar.render(stateWith({ sessions: [buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Primary', availability: 'live' })] }))

    const button: HTMLButtonElement = rowButtonOf({ element, sessionId: PRIMARY_ID })
    expect(button.querySelector('.session__title')?.textContent).toBe('Primary')
    expect(button.querySelector('.session__id')?.textContent).toBe(PRIMARY_ID.slice(0, 8))
    expect(button.querySelector('.session__state')?.textContent).toBe('live · idle')
  })

  it('WHEN a headless run or sub-agent row is drawn THEN it carries a muted tag with its role, and a primary row has none', () => {
    const { sidebar, element } = mountSidebar()

    sidebar.render(
      stateWith({
        sessions: [
          buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Primary', availability: 'live' }),
          buildSidebarSession({ sessionId: HEADLESS_ID, label: 'Headless run', availability: 'live', parentSessionId: PRIMARY_ID, sessionRole: 'headless', activity: 'working' }),
          buildSidebarSession({ sessionId: SUB_AGENT_ID, label: 'Sub-agent', availability: 'live', parentSessionId: HEADLESS_ID, sessionRole: 'sub_agent', activity: 'working' })
        ]
      })
    )

    expect(tagTextsOf({ row: rowOf({ element, sessionId: PRIMARY_ID }) })).toEqual([])
    expect(tagTextsOf({ row: rowOf({ element, sessionId: HEADLESS_ID }) })).toEqual(['headless'])
    expect(tagTextsOf({ row: rowOf({ element, sessionId: SUB_AGENT_ID }) })).toEqual(['sub-agent'])
  })

  it('WHEN a session names a parent that is not listed THEN its row shows a muted parent hint with the parent short id', () => {
    const { sidebar, element } = mountSidebar()

    sidebar.render(
      stateWith({
        sessions: [
          buildSidebarSession({ sessionId: ORPHAN_ID, label: 'Orphan', availability: 'live', parentSessionId: MISSING_PARENT_ID, sessionRole: 'sub_agent', activity: 'working' })
        ]
      })
    )

    expect(tagTextsOf({ row: rowOf({ element, sessionId: ORPHAN_ID }) })).toEqual(['sub-agent', `parent ${MISSING_PARENT_ID.slice(0, 8)}`])
    expect(depthClassOf({ row: rowOf({ element, sessionId: ORPHAN_ID }) })).toBe('session-row--depth-0')
  })

  it('WHEN a parent row has children THEN its toggle shows the child count, reads expanded and keeps the children visible', () => {
    const { sidebar, element } = mountSidebar()

    sidebar.render(
      stateWith({
        sessions: [
          buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Primary', availability: 'live' }),
          buildSidebarSession({ sessionId: HEADLESS_ID, label: 'Headless run', availability: 'live', parentSessionId: PRIMARY_ID, sessionRole: 'headless', activity: 'working' }),
          buildSidebarSession({ sessionId: SECOND_CHILD_ID, label: 'Second child', availability: 'live', parentSessionId: PRIMARY_ID, sessionRole: 'sub_agent', activity: 'working' })
        ]
      })
    )

    const toggle: HTMLButtonElement | null = toggleOf({ element, sessionId: PRIMARY_ID })
    expect(toggle?.textContent).toBe('▾ 2')
    expect(toggle?.getAttribute('aria-expanded')).toBe('true')
    expect(toggle?.dataset.control).toBe('toggle-children')
    expect(toggleOf({ element, sessionId: HEADLESS_ID })).toBeNull()
    expect(rowButtonOf({ element, sessionId: HEADLESS_ID })).not.toBeNull()
  })

  it('WHEN the toggle is pressed THEN the children are hidden, the toggle reads collapsed with the count, and no row is selected', () => {
    const { sidebar, element, reported } = mountSidebar()
    sidebar.render(
      stateWith({
        sessions: [
          buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Primary', availability: 'live' }),
          buildSidebarSession({ sessionId: HEADLESS_ID, label: 'Headless run', availability: 'live', parentSessionId: PRIMARY_ID, sessionRole: 'headless', activity: 'working' }),
          buildSidebarSession({ sessionId: SECOND_CHILD_ID, label: 'Second child', availability: 'live', parentSessionId: PRIMARY_ID, sessionRole: 'sub_agent', activity: 'working' })
        ]
      })
    )

    toggleOf({ element, sessionId: PRIMARY_ID })?.click()

    const toggle: HTMLButtonElement | null = toggleOf({ element, sessionId: PRIMARY_ID })
    expect(toggle?.textContent).toBe('▸ 2')
    expect(toggle?.getAttribute('aria-expanded')).toBe('false')
    expect(element.querySelector(`button[data-session-id="${HEADLESS_ID}"]`)).toBeNull()
    expect(element.querySelector(`button[data-session-id="${SECOND_CHILD_ID}"]`)).toBeNull()
    expect(rowButtonOf({ element, sessionId: PRIMARY_ID })).not.toBeNull()
    expect(reported).toEqual([])
  })

  it('WHEN the sidebar draws again after another session changed THEN a collapsed parent stays collapsed', () => {
    const { sidebar, element } = mountSidebar()
    const primary: SidebarSession = buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Primary', availability: 'live' })
    const headless: SidebarSession = buildSidebarSession({ sessionId: HEADLESS_ID, label: 'Headless run', availability: 'live', parentSessionId: PRIMARY_ID, sessionRole: 'headless', activity: 'working' })
    sidebar.render(stateWith({ sessions: [primary, headless] }))
    toggleOf({ element, sessionId: PRIMARY_ID })?.click()

    sidebar.render(
      stateWith({
        sessions: [primary, headless, buildSidebarSession({ sessionId: ORPHAN_ID, label: 'Unrelated', availability: 'stopped' })]
      })
    )

    expect(toggleOf({ element, sessionId: PRIMARY_ID })?.textContent).toBe('▸ 1')
    expect(element.querySelector(`button[data-session-id="${HEADLESS_ID}"]`)).toBeNull()
  })

  it('WHEN a collapsed parent is pressed again THEN its children show again', () => {
    const { sidebar, element } = mountSidebar()
    sidebar.render(
      stateWith({
        sessions: [
          buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Primary', availability: 'live' }),
          buildSidebarSession({ sessionId: HEADLESS_ID, label: 'Headless run', availability: 'live', parentSessionId: PRIMARY_ID, sessionRole: 'headless', activity: 'working' })
        ]
      })
    )
    toggleOf({ element, sessionId: PRIMARY_ID })?.click()

    toggleOf({ element, sessionId: PRIMARY_ID })?.click()

    expect(toggleOf({ element, sessionId: PRIMARY_ID })?.getAttribute('aria-expanded')).toBe('true')
    expect(rowButtonOf({ element, sessionId: HEADLESS_ID })).not.toBeNull()
  })

  it('WHEN a child row is chosen THEN the sidebar reports that child node and session id', () => {
    const { sidebar, element, reported } = mountSidebar()
    sidebar.render(
      stateWith({
        sessions: [
          buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Primary', availability: 'live' }),
          buildSidebarSession({ sessionId: HEADLESS_ID, label: 'Headless run', availability: 'live', parentSessionId: PRIMARY_ID, sessionRole: 'headless', activity: 'working' })
        ]
      })
    )

    rowButtonOf({ element, sessionId: HEADLESS_ID }).click()

    expect(reported).toEqual([{ action: 'select', input: { nodeId: LOCAL_NODE_ID, sessionId: HEADLESS_ID } }])
  })

  it('WHEN a parent row is chosen THEN the sidebar selects the parent and its children stay expanded', () => {
    const { sidebar, element, reported } = mountSidebar()
    sidebar.render(
      stateWith({
        sessions: [
          buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Primary', availability: 'live' }),
          buildSidebarSession({ sessionId: HEADLESS_ID, label: 'Headless run', availability: 'live', parentSessionId: PRIMARY_ID, sessionRole: 'headless', activity: 'working' })
        ]
      })
    )

    rowButtonOf({ element, sessionId: PRIMARY_ID }).click()

    expect(reported).toEqual([{ action: 'select', input: { nodeId: LOCAL_NODE_ID, sessionId: PRIMARY_ID } }])
    expect(toggleOf({ element, sessionId: PRIMARY_ID })?.getAttribute('aria-expanded')).toBe('true')
  })

  it('WHEN a remote node lists nested sessions THEN its rows nest the same way and report the remote node id', () => {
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
            sessionRole: 'sub_agent',
            activity: 'working'
          })
        ]
      })
    )

    const childRow: HTMLElement = rowOf({ element, sessionId: REMOTE_CHILD_ID, nodeId: REMOTE_NODE_ID })
    expect(depthClassOf({ row: childRow })).toBe('session-row--depth-1')
    expect(tagTextsOf({ row: childRow })).toEqual(['sub-agent'])
    rowButtonOf({ element, sessionId: REMOTE_CHILD_ID, nodeId: REMOTE_NODE_ID }).click()
    expect(reported).toEqual([{ action: 'select', input: { nodeId: REMOTE_NODE_ID, sessionId: REMOTE_CHILD_ID } }])
  })

  it('WHEN sessions name each other THEN both rows still show', () => {
    const { sidebar, element } = mountSidebar()

    sidebar.render(
      stateWith({
        sessions: [
          buildSidebarSession({ sessionId: HEADLESS_ID, label: 'Newer', availability: 'live', parentSessionId: PRIMARY_ID, updatedAt: LATER, activity: 'working' }),
          buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Older', availability: 'live', parentSessionId: HEADLESS_ID, updatedAt: EARLIER })
        ]
      })
    )

    expect(sessionRowsOf({ element })).toHaveLength(2)
    expect(rowButtonOf({ element, sessionId: HEADLESS_ID })).not.toBeNull()
    expect(rowButtonOf({ element, sessionId: PRIMARY_ID })).not.toBeNull()
  })

  it('WHEN the helper sends no parent or role fields THEN every row is flat, with no tag, toggle or nesting', () => {
    const { sidebar, element } = mountSidebar()
    const legacyPrimary: Partial<SidebarSession> = { ...buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Legacy primary', availability: 'live' }) }
    const legacyChild: Partial<SidebarSession> = { ...buildSidebarSession({ sessionId: HEADLESS_ID, label: 'Legacy child', availability: 'live' }) }
    delete legacyPrimary.parentSessionId
    delete legacyPrimary.sessionRole
    delete legacyChild.parentSessionId
    delete legacyChild.sessionRole

    sidebar.render(stateWith({ sessions: [legacyPrimary as SidebarSession, legacyChild as SidebarSession] }))

    const rows: HTMLElement[] = sessionRowsOf({ element })
    expect(rows.map((row: HTMLElement): string | undefined => depthClassOf({ row }))).toEqual([
      'session-row--depth-0',
      'session-row--depth-0'
    ])
    expect(rows.map((row: HTMLElement): string[] => tagTextsOf({ row }))).toEqual([[], []])
    expect(element.querySelector('button.tree-toggle')).toBeNull()
  })

  it('WHEN roots arrive live first and stopped last THEN the rows keep that order and only siblings sort by updatedAt', () => {
    const { sidebar, element } = mountSidebar()

    sidebar.render(
      stateWith({
        sessions: [
          buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Live, older', availability: 'live', updatedAt: EARLIER }),
          buildSidebarSession({ sessionId: HEADLESS_ID, label: 'Older child', availability: 'stopped', parentSessionId: PRIMARY_ID, updatedAt: EARLIER }),
          buildSidebarSession({ sessionId: SECOND_CHILD_ID, label: 'Newer child', availability: 'stopped', parentSessionId: PRIMARY_ID, updatedAt: LATER }),
          buildSidebarSession({ sessionId: ORPHAN_ID, label: 'Stopped, newer', availability: 'stopped', updatedAt: LATER })
        ]
      })
    )

    toggleOf({ element, sessionId: PRIMARY_ID })?.click()
    expect(sessionRowsOf({ element }).map((row: HTMLElement): string | null => labelOf({ row }))).toEqual([
      'Live, older',
      'Newer child',
      'Older child',
      'Stopped, newer'
    ])
  })

  describe('the selected session under a collapsed parent', () => {
    const nestedSessions: readonly SidebarSession[] = [
      buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Primary', availability: 'live' }),
      buildSidebarSession({ sessionId: HEADLESS_ID, label: 'Headless run', availability: 'live', parentSessionId: PRIMARY_ID, sessionRole: 'headless', activity: 'working' }),
      buildSidebarSession({ sessionId: SUB_AGENT_ID, label: 'Sub-agent', availability: 'live', parentSessionId: HEADLESS_ID, sessionRole: 'sub_agent', activity: 'working' })
    ]
    const subAgentRef: SessionRef = { nodeId: LOCAL_NODE_ID, sessionId: SUB_AGENT_ID }

    it('WHEN the app opens a session whose ancestors are collapsed THEN every ancestor expands and the selected row shows', () => {
      const { sidebar, element } = mountSidebar()
      sidebar.render(stateWith({ sessions: nestedSessions }))
      toggleOf({ element, sessionId: HEADLESS_ID })?.click()
      toggleOf({ element, sessionId: PRIMARY_ID })?.click()

      sidebar.render(stateWith({ sessions: nestedSessions, selectedSession: subAgentRef }))

      expect(rowButtonOf({ element, sessionId: SUB_AGENT_ID }).getAttribute('aria-current')).toBe('true')
      expect(toggleOf({ element, sessionId: PRIMARY_ID })?.getAttribute('aria-expanded')).toBe('true')
      expect(toggleOf({ element, sessionId: HEADLESS_ID })?.getAttribute('aria-expanded')).toBe('true')
    })

    it('WHEN the user collapses a parent of the selected session THEN it collapses and its row marks the hidden selection', () => {
      const { sidebar, element } = mountSidebar()
      sidebar.render(stateWith({ sessions: nestedSessions, selectedSession: subAgentRef }))

      toggleOf({ element, sessionId: PRIMARY_ID })?.click()

      const primaryRow: HTMLElement = rowOf({ element, sessionId: PRIMARY_ID })
      expect(element.querySelector(`button[data-session-id="${SUB_AGENT_ID}"]`)).toBeNull()
      expect(primaryRow.classList.contains('session-row--holds-selection')).toBe(true)
      expect(toggleOf({ element, sessionId: PRIMARY_ID })?.getAttribute('aria-label')).toBe(
        'Expand Primary, 1 child session, contains the selected session'
      )
    })

    it('WHEN the list refreshes with the same selection THEN the parent the user collapsed stays collapsed', () => {
      const { sidebar, element } = mountSidebar()
      sidebar.render(stateWith({ sessions: nestedSessions, selectedSession: subAgentRef }))
      toggleOf({ element, sessionId: PRIMARY_ID })?.click()

      sidebar.render(
        stateWith({
          sessions: [...nestedSessions, buildSidebarSession({ sessionId: ORPHAN_ID, label: 'Unrelated', availability: 'stopped' })],
          selectedSession: subAgentRef
        })
      )

      expect(toggleOf({ element, sessionId: PRIMARY_ID })?.getAttribute('aria-expanded')).toBe('false')
      expect(rowOf({ element, sessionId: PRIMARY_ID }).classList.contains('session-row--holds-selection')).toBe(true)
    })

    it('WHEN the selected row is visible THEN no parent row marks a hidden selection', () => {
      const { sidebar, element } = mountSidebar()

      sidebar.render(stateWith({ sessions: nestedSessions, selectedSession: subAgentRef }))

      expect(element.querySelector('.session-row--holds-selection')).toBeNull()
      expect(toggleOf({ element, sessionId: PRIMARY_ID })?.getAttribute('aria-label')).toBe('Collapse Primary, 1 child session')
    })

    it('WHEN a collapsed parent holds no selected session THEN its row carries no selection mark', () => {
      const { sidebar, element } = mountSidebar()
      sidebar.render(stateWith({ sessions: nestedSessions, selectedSession: { nodeId: LOCAL_NODE_ID, sessionId: PRIMARY_ID } }))

      toggleOf({ element, sessionId: HEADLESS_ID })?.click()

      expect(element.querySelector('.session-row--holds-selection')).toBeNull()
    })
  })

  it('WHEN the toggle has keyboard focus and is pressed THEN focus stays on the redrawn toggle', () => {
    const { sidebar, element } = mountSidebar()
    document.body.append(element)
    sidebar.render(
      stateWith({
        sessions: [
          buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Primary', availability: 'live' }),
          buildSidebarSession({ sessionId: HEADLESS_ID, label: 'Headless run', availability: 'live', parentSessionId: PRIMARY_ID, sessionRole: 'headless', activity: 'working' })
        ]
      })
    )
    const toggle: HTMLButtonElement | null = toggleOf({ element, sessionId: PRIMARY_ID })
    toggle?.focus()

    toggle?.click()

    expect(document.activeElement).toBe(toggleOf({ element, sessionId: PRIMARY_ID }))
    expect(document.activeElement?.getAttribute('aria-expanded')).toBe('false')
    element.remove()
  })

  it('WHEN a row is deeper than the deepest indent step THEN it keeps the deepest indent class', () => {
    const { sidebar, element } = mountSidebar()
    const chainIds: string[] = [0, 1, 2, 3, 4, 5, 6].map((level: number): string => `7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f1${level}`)

    sidebar.render(
      stateWith({
        sessions: chainIds.map(
          (sessionId: string, level: number): SidebarSession =>
            buildSidebarSession({
              sessionId,
              label: `Level ${level}`,
              availability: 'live',
              activity: 'working',
              parentSessionId: level === 0 ? null : chainIds[level - 1]
            })
        )
      })
    )

    expect(depthClassOf({ row: rowOf({ element, sessionId: chainIds[6] }) })).toBe('session-row--depth-5')
    expect(element.querySelector('[style]')).toBeNull()
  })
})

/** The **Hide finished sub-agents** toggle in the sidebar footer. */
function finishedToggleOf({ element }: { readonly element: HTMLElement }): HTMLButtonElement {
  const button: HTMLButtonElement | null = element.querySelector<HTMLButtonElement>('button[data-control="toggle-finished-sub-agents"]')
  if (button === null) throw new Error('No finished sub-agents toggle')
  return button
}

/** The muted `+K hidden` hint of a row, or null when the row hides nothing. */
function hiddenHintOf({ row }: { readonly row: HTMLElement }): string | null {
  return row.querySelector('.tree-hidden-hint')?.textContent ?? null
}

/** The labels of the rows drawn, in DOM order. */
function labelsOf({ element }: { readonly element: HTMLElement }): (string | null)[] {
  return sessionRowsOf({ element }).map((row: HTMLElement): string | null => labelOf({ row }))
}

/** The session ids of every row button drawn, in DOM order. */
function drawnSessionIdsOf({ element }: { readonly element: HTMLElement }): string[] {
  return [...element.querySelectorAll<HTMLButtonElement>('button[data-control="session"]')].map(
    (button: HTMLButtonElement): string => button.dataset.sessionId ?? ''
  )
}

describe('SessionSidebar finished sub-agents (113.a.2.12 §4)', () => {
  it('WHEN a sub-agent is finished THEN it stays in the list by default and the hide toggle reads off', () => {
    const { sidebar, element } = mountSidebar()

    sidebar.render(
      stateWith({
        sessions: [
          buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Primary', availability: 'live' }),
          buildSidebarSession({ sessionId: SUB_AGENT_ID, label: 'Finished', availability: 'live', parentSessionId: PRIMARY_ID, sessionRole: 'sub_agent' }),
          buildSidebarSession({ sessionId: SECOND_CHILD_ID, label: 'Running', availability: 'live', parentSessionId: PRIMARY_ID, sessionRole: 'sub_agent', activity: 'working' })
        ]
      })
    )

    expect(labelsOf({ element })).toEqual(['Primary', 'Finished', 'Running'])
    expect(toggleOf({ element, sessionId: PRIMARY_ID })?.textContent).toBe('▾ 2')
    expect(hiddenHintOf({ row: rowOf({ element, sessionId: PRIMARY_ID }) })).toBeNull()
    expect(finishedToggleOf({ element }).textContent).toBe('Hide finished sub-agents')
    expect(finishedToggleOf({ element }).getAttribute('aria-pressed')).toBe('false')
    expect(finishedToggleOf({ element }).classList.contains('is-on')).toBe(false)
  })

  it('WHEN a parent has only finished children THEN it starts collapsed with a count, and pressing it shows the children nested', () => {
    const { sidebar, element } = mountSidebar()
    sidebar.render(
      stateWith({
        sessions: [
          buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Primary', availability: 'stopped' }),
          buildSidebarSession({ sessionId: SUB_AGENT_ID, label: 'Finished A', availability: 'stopped', parentSessionId: PRIMARY_ID, sessionRole: 'sub_agent' }),
          buildSidebarSession({ sessionId: SECOND_CHILD_ID, label: 'Finished B', availability: 'stopped', parentSessionId: PRIMARY_ID, sessionRole: 'sub_agent' })
        ]
      })
    )

    const toggle: HTMLButtonElement | null = toggleOf({ element, sessionId: PRIMARY_ID })
    expect(toggle?.getAttribute('aria-expanded')).toBe('false')
    expect(toggle?.textContent).toBe('▸ 2')
    expect(labelsOf({ element })).toEqual(['Primary'])

    toggle?.click()

    expect(toggleOf({ element, sessionId: PRIMARY_ID })?.getAttribute('aria-expanded')).toBe('true')
    expect(labelsOf({ element })).toEqual(['Primary', 'Finished A', 'Finished B'])
    expect(depthClassOf({ row: rowOf({ element, sessionId: SUB_AGENT_ID }) })).toBe('session-row--depth-1')
    expect(depthClassOf({ row: rowOf({ element, sessionId: SECOND_CHILD_ID }) })).toBe('session-row--depth-1')
  })

  it('WHEN a parent has a working child THEN it starts expanded and the child shows', () => {
    const { sidebar, element } = mountSidebar()
    sidebar.render(
      stateWith({
        sessions: [
          buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Primary', availability: 'live' }),
          buildSidebarSession({ sessionId: SUB_AGENT_ID, label: 'Running', availability: 'live', parentSessionId: PRIMARY_ID, sessionRole: 'sub_agent', activity: 'working' })
        ]
      })
    )

    expect(toggleOf({ element, sessionId: PRIMARY_ID })?.getAttribute('aria-expanded')).toBe('true')
    expect(rowButtonOf({ element, sessionId: SUB_AGENT_ID })).not.toBeNull()
  })

  it('WHEN the user collapses an in-progress parent THEN the collapse sticks across a list refresh', () => {
    const { sidebar, element } = mountSidebar()
    const primary: SidebarSession = buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Primary', availability: 'live' })
    const running: SidebarSession = buildSidebarSession({ sessionId: SUB_AGENT_ID, label: 'Running', availability: 'live', parentSessionId: PRIMARY_ID, sessionRole: 'sub_agent', activity: 'working' })
    sidebar.render(stateWith({ sessions: [primary, running] }))

    toggleOf({ element, sessionId: PRIMARY_ID })?.click()
    sidebar.render(stateWith({ sessions: [primary, running, buildSidebarSession({ sessionId: ORPHAN_ID, label: 'Unrelated', availability: 'stopped' })] }))

    expect(toggleOf({ element, sessionId: PRIMARY_ID })?.getAttribute('aria-expanded')).toBe('false')
    expect(labelsOf({ element })).toEqual(['Primary', 'Unrelated'])
  })

  it('WHEN the hide toggle is pressed THEN finished sub-agents go, the selected one stays, and the parent shows the hidden count', () => {
    const { sidebar, element } = mountSidebar()
    sidebar.render(
      stateWith({
        sessions: [
          buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Primary', availability: 'live' }),
          buildSidebarSession({ sessionId: SUB_AGENT_ID, label: 'Finished', availability: 'live', parentSessionId: PRIMARY_ID, sessionRole: 'sub_agent' }),
          buildSidebarSession({ sessionId: SECOND_CHILD_ID, label: 'Selected', availability: 'live', parentSessionId: PRIMARY_ID, sessionRole: 'sub_agent' }),
          buildSidebarSession({ sessionId: THIRD_CHILD_ID, label: 'Third', availability: 'live', parentSessionId: PRIMARY_ID, sessionRole: 'sub_agent' })
        ],
        selectedSession: { nodeId: LOCAL_NODE_ID, sessionId: SECOND_CHILD_ID }
      })
    )

    finishedToggleOf({ element }).click()

    expect(labelsOf({ element })).toEqual(['Primary', 'Selected'])
    expect(toggleOf({ element, sessionId: PRIMARY_ID })?.textContent).toBe('▾ 1')
    expect(hiddenHintOf({ row: rowOf({ element, sessionId: PRIMARY_ID }) })).toBe('+2 hidden')
    expect(rowButtonOf({ element, sessionId: SECOND_CHILD_ID }).getAttribute('aria-current')).toBe('true')
    expect(finishedToggleOf({ element }).getAttribute('aria-pressed')).toBe('true')
    expect(finishedToggleOf({ element }).classList.contains('is-on')).toBe(true)

    finishedToggleOf({ element }).click()

    expect(labelsOf({ element })).toEqual(['Primary', 'Finished', 'Selected', 'Third'])
    expect(hiddenHintOf({ row: rowOf({ element, sessionId: PRIMARY_ID }) })).toBeNull()
    expect(finishedToggleOf({ element }).getAttribute('aria-pressed')).toBe('false')
  })

  it('WHEN a finished session is selected under parents that start collapsed THEN every ancestor expands and the row shows', () => {
    const { sidebar, element } = mountSidebar()

    sidebar.render(
      stateWith({
        sessions: [
          buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Primary', availability: 'stopped' }),
          buildSidebarSession({ sessionId: HEADLESS_ID, label: 'Headless run', availability: 'stopped', parentSessionId: PRIMARY_ID, sessionRole: 'headless' }),
          buildSidebarSession({ sessionId: SUB_AGENT_ID, label: 'Finished', availability: 'stopped', parentSessionId: HEADLESS_ID, sessionRole: 'sub_agent' })
        ],
        selectedSession: { nodeId: LOCAL_NODE_ID, sessionId: SUB_AGENT_ID }
      })
    )

    expect(toggleOf({ element, sessionId: PRIMARY_ID })?.getAttribute('aria-expanded')).toBe('true')
    expect(toggleOf({ element, sessionId: HEADLESS_ID })?.getAttribute('aria-expanded')).toBe('true')
    expect(rowButtonOf({ element, sessionId: SUB_AGENT_ID }).getAttribute('aria-current')).toBe('true')
  })

  it('WHEN every session is stopped and the hide toggle is off THEN every listed session is reachable by expanding its parents', () => {
    const { sidebar, element } = mountSidebar()
    const listedSessionIds: string[] = [PRIMARY_ID, SUB_AGENT_ID, SECOND_CHILD_ID, HEADLESS_ID, ORPHAN_ID]

    sidebar.render(
      stateWith({
        sessions: [
          buildSidebarSession({ sessionId: PRIMARY_ID, label: 'Primary', availability: 'stopped' }),
          buildSidebarSession({ sessionId: HEADLESS_ID, label: 'Headless run', availability: 'stopped', parentSessionId: PRIMARY_ID, sessionRole: 'headless' }),
          buildSidebarSession({ sessionId: SUB_AGENT_ID, label: 'Sub-agent', availability: 'stopped', parentSessionId: HEADLESS_ID, sessionRole: 'sub_agent' }),
          buildSidebarSession({ sessionId: SECOND_CHILD_ID, label: 'Second child', availability: 'stopped', parentSessionId: PRIMARY_ID, sessionRole: 'sub_agent' }),
          buildSidebarSession({ sessionId: ORPHAN_ID, label: 'Stopped root', availability: 'stopped' })
        ]
      })
    )
    expect(drawnSessionIdsOf({ element })).not.toContain(SUB_AGENT_ID)

    for (let pass: number = 0; pass < listedSessionIds.length; pass += 1) {
      const collapsedToggle: HTMLButtonElement | null = element.querySelector<HTMLButtonElement>('button.tree-toggle[aria-expanded="false"]')
      if (collapsedToggle === null) break
      collapsedToggle.click()
    }

    expect(drawnSessionIdsOf({ element }).sort()).toEqual([...listedSessionIds].sort())
  })
})
