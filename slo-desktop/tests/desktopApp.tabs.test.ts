// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { HistoryEventView, HistoryFollowUpdate, NodeView, SidebarSession } from '../src/shared/contract'
import { BACK_TO_MAIN_LABEL, SUB_AGENT_READ_ONLY_REASON } from '../src/renderer/src/app/composerAvailability'
import { MAX_CONCURRENT_FOLLOWS } from '../src/renderer/src/session/tabFollowPlanner'
import {
  buildLocalNodeView,
  buildSidebarSession,
  chatHeadingText,
  composerReasonText,
  composerTextarea,
  createScriptedBridge,
  mountDesktopApp,
  type MountedDesktopApp,
  type ScriptedDesktopBridge
} from './fixtures/scriptedDesktopBridge'

/**
 * 114.a.3 journey: a root session with sub-agents opens as tabs, followed live under the node budget, through the
 * real `DesktopApp` and the scripted bridge (the process boundary).
 */

const MAIN: string = '10000000-0000-4000-8000-000000000001'
const ORCHESTRATOR: string = '10000000-0000-4000-8000-000000000002'
const IMPLEMENTER: string = '10000000-0000-4000-8000-000000000003'
const REVIEWER: string = '10000000-0000-4000-8000-000000000004'
const LINT: string = '10000000-0000-4000-8000-000000000005'
const NEWCOMER: string = '10000000-0000-4000-8000-000000000006'
const REMOTE_NODE: string = '0b7e6c52-9f1a-4d4e-8c2b-3a5f6e7d8c90'

let mounted: MountedDesktopApp | null = null

afterEach(() => {
  mounted?.dispose()
  mounted = null
  vi.restoreAllMocks()
})

/** Main (live, hosted here) → orchestrator (headless) → implementer (working), reviewer (stopped); Main → lint (working). */
function workflowSessions({ nodeId = 'local' }: { readonly nodeId?: string } = {}): SidebarSession[] {
  return [
    buildSidebarSession({ sessionId: MAIN, label: 'Refactor auth flow', availability: 'live', activity: 'working', hostedByThisDesktop: true, nodeId }),
    buildSidebarSession({
      sessionId: ORCHESTRATOR,
      label: 'orchestrator',
      availability: 'headless',
      activity: 'working',
      parentSessionId: MAIN,
      sessionRole: 'headless',
      updatedAt: '2026-11-28T10:01:00Z',
      nodeId
    }),
    buildSidebarSession({
      sessionId: LINT,
      label: 'lint-fixer',
      availability: 'headless',
      activity: 'working',
      parentSessionId: MAIN,
      sessionRole: 'sub_agent',
      updatedAt: '2026-11-28T10:02:00Z',
      nodeId
    }),
    buildSidebarSession({
      sessionId: IMPLEMENTER,
      label: 'implementer',
      availability: 'headless',
      activity: 'working',
      parentSessionId: ORCHESTRATOR,
      sessionRole: 'sub_agent',
      updatedAt: '2026-11-28T10:03:00Z',
      nodeId
    }),
    buildSidebarSession({
      sessionId: REVIEWER,
      label: 'reviewer',
      availability: 'stopped',
      parentSessionId: ORCHESTRATOR,
      sessionRole: 'sub_agent',
      updatedAt: '2026-11-28T10:04:00Z',
      nodeId
    })
  ]
}

function event({
  sequence,
  kind,
  text = null,
  toolName = null,
  toolOutput = null
}: {
  readonly sequence: number
  readonly kind: HistoryEventView['kind']
  readonly text?: string | null
  readonly toolName?: string | null
  readonly toolOutput?: string | null
}): HistoryEventView {
  return {
    eventId: `event-${sequence}`,
    sequence,
    turnId: 'turn-1',
    iteration: 0,
    kind,
    recordedAt: '2026-11-28T10:00:00Z',
    text,
    deltaKind: null,
    blockId: null,
    toolName,
    toolCallId: toolName === null ? null : 'call-1',
    toolInputPreview: null,
    toolOutput,
    errorMessage: null,
    channelMessageId: null,
    resultText: null,
    commandStatus: null,
    restoreDraft: null,
    previousModelName: null,
    previousReasoningLevel: null,
    modelName: null,
    reasoningLevel: null
  }
}

function answerUpdate({ sessionId, text, sequence = 1 }: { readonly sessionId: string; readonly text: string; readonly sequence?: number }): HistoryFollowUpdate {
  return {
    kind: 'history_events',
    page: { sessionId, events: [event({ sequence, kind: 'assistant_message', text })], lastSequence: sequence, revision: 'rev-1', earlierOmitted: false },
    error: null
  }
}

function mountWith(scripted: ScriptedDesktopBridge): HTMLElement {
  mounted = mountDesktopApp({ bridge: scripted.bridge })
  return mounted.root
}

function tabIds(root: HTMLElement, row: number): string[] {
  const lists: HTMLElement[] = [...root.querySelectorAll<HTMLElement>('.session-tabs [role="tablist"]')]
  return [...(lists[row]?.querySelectorAll<HTMLElement>('[role="tab"]') ?? [])].map((tab: HTMLElement): string => tab.dataset.sessionId ?? '')
}

function tabButton(root: HTMLElement, sessionId: string): HTMLButtonElement {
  const button: HTMLButtonElement | null = root.querySelector<HTMLButtonElement>(`.session-tabs [role="tab"][data-session-id="${sessionId}"]`)
  if (button === null) throw new Error(`No tab for ${sessionId}`)
  return button
}

function chatText(root: HTMLElement): string {
  return root.querySelector('.transcript')?.textContent ?? ''
}

async function openMainOf(scripted: ScriptedDesktopBridge): Promise<HTMLElement> {
  const root: HTMLElement = mountWith(scripted)
  await vi.waitFor(() => expect(chatHeadingText(root)).toBe('Refactor auth flow'))
  await vi.waitFor(() => expect(scripted.openFollowCount()).toBeGreaterThan(0))
  return root
}

function selectedWorkflow(): ScriptedDesktopBridge {
  return createScriptedBridge({ sessions: workflowSessions(), preferences: { selectedSessionId: MAIN, sidebarWidthPx: 300 } })
}

describe('DesktopApp sub-agent tabs (114.a.3)', () => {
  it('shows Main with its direct children as tabs, and follows Main and every running tab but no stopped one', async () => {
    const scripted: ScriptedDesktopBridge = selectedWorkflow()
    const root: HTMLElement = await openMainOf(scripted)

    await vi.waitFor(() => expect(scripted.openFollowSessionIds().sort()).toEqual([MAIN, ORCHESTRATOR, IMPLEMENTER, LINT].sort()))
    expect(tabIds(root, 0)).toEqual([MAIN, ORCHESTRATOR, LINT])
    expect(scripted.callsTo('followSessionHistory')[0].input).toEqual({ sessionId: MAIN, nodeId: 'local', afterSequence: 0, revision: 'rev-1' })
    expect(root.querySelectorAll('li.session-row')).toHaveLength(1)
    expect(root.querySelector('.session-row__badge')?.textContent).toContain('4 agents')
  })

  it('adds a new child as a tab at the end on the next list refresh, without moving the others', async () => {
    const scripted: ScriptedDesktopBridge = selectedWorkflow()
    const root: HTMLElement = await openMainOf(scripted)

    scripted.script.sessions = [
      ...workflowSessions(),
      buildSidebarSession({ sessionId: NEWCOMER, label: 'docs', availability: 'live', activity: 'working', parentSessionId: MAIN, updatedAt: '2026-11-28T09:00:00Z' })
    ]
    window.dispatchEvent(new Event('focus'))

    await vi.waitFor(() => expect(tabIds(root, 0)).toEqual([MAIN, ORCHESTRATOR, LINT, NEWCOMER]))
  })

  it('switches to a followed tab without reading it again, and reads a stopped tab once when it is opened', async () => {
    const scripted: ScriptedDesktopBridge = selectedWorkflow()
    scripted.script.historyEvents = { [REVIEWER]: [event({ sequence: 1, kind: 'assistant_message', text: 'review notes' })] }
    const root: HTMLElement = await openMainOf(scripted)
    await vi.waitFor(() => expect(scripted.openFollowSessionIds()).toContain(IMPLEMENTER))
    scripted.emitFollowUpdateTo({ sessionId: IMPLEMENTER, update: answerUpdate({ sessionId: IMPLEMENTER, text: 'implementing step 2' }) })

    tabButton(root, ORCHESTRATOR).click()
    await vi.waitFor(() => expect(tabIds(root, 1)).toEqual([ORCHESTRATOR, IMPLEMENTER, REVIEWER]))
    tabButton(root, IMPLEMENTER).click()
    await vi.waitFor(() => expect(chatHeadingText(root)).toBe('implementer'))

    expect(chatText(root)).toContain('implementing step 2')
    const readIds: unknown[] = scripted.callsTo('readSessionHistory').map((call) => (call.input as { sessionId: string }).sessionId)
    expect(readIds).not.toContain(IMPLEMENTER)

    tabButton(root, REVIEWER).click()
    await vi.waitFor(() => expect(chatText(root)).toContain('review notes'))
    await vi.waitFor(() => expect(scripted.openFollowSessionIds()).toContain(REVIEWER))
  })

  it('shows an unread dot for a background tab with new output and clears it when the tab is opened', async () => {
    const scripted: ScriptedDesktopBridge = selectedWorkflow()
    const root: HTMLElement = await openMainOf(scripted)
    await vi.waitFor(() => expect(scripted.openFollowSessionIds()).toContain(LINT))

    scripted.emitFollowUpdateTo({ sessionId: LINT, update: answerUpdate({ sessionId: LINT, text: 'fixed 3 warnings' }) })

    await vi.waitFor(() => expect(tabButton(root, LINT).querySelector('.tab__unread')).not.toBeNull())
    expect(chatText(root)).not.toContain('fixed 3 warnings')
    tabButton(root, LINT).click()
    await vi.waitFor(() => expect(chatText(root)).toContain('fixed 3 warnings'))
    expect(tabButton(root, LINT).querySelector('.tab__unread')).toBeNull()
  })

  it('makes the composer read-only with Back to Main in a sub-agent tab, and hides Resume and Stop', async () => {
    const scripted: ScriptedDesktopBridge = selectedWorkflow()
    const root: HTMLElement = await openMainOf(scripted)
    await vi.waitFor(() => expect(root.querySelector<HTMLElement>('.chat-actions')?.hidden).toBe(false))

    tabButton(root, LINT).click()
    await vi.waitFor(() => expect(composerReasonText(root)).toBe(SUB_AGENT_READ_ONLY_REASON))
    expect(composerTextarea(root).disabled).toBe(true)
    expect(root.querySelector<HTMLElement>('.chat-actions')?.hidden).toBe(true)
    const backButton: HTMLButtonElement | null = root.querySelector<HTMLButtonElement>('.composer-foot__action')
    expect(backButton?.textContent).toBe(BACK_TO_MAIN_LABEL)

    backButton?.click()
    await vi.waitFor(() => expect(chatHeadingText(root)).toBe('Refactor auth flow'))
    expect(composerTextarea(root).disabled).toBe(false)
  })

  it('opens the root with the child tab active when the saved selection names a child, and saves the root id', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: workflowSessions(),
      preferences: { selectedSessionId: IMPLEMENTER, sidebarWidthPx: 300 }
    })
    const root: HTMLElement = mountWith(scripted)

    await vi.waitFor(() => expect(chatHeadingText(root)).toBe('implementer'))
    expect(root.querySelector(`button[data-control="session"][data-session-id="${MAIN}"]`)?.getAttribute('aria-current')).toBe('true')
    await vi.waitFor(() => expect(scripted.script.preferences.selectedSessionId).toBe(MAIN))
    expect(tabIds(root, 1)).toEqual([ORCHESTRATOR, IMPLEMENTER, REVIEWER])
  })

  it('opens the first agent that is not stopped from the sidebar badge, without selecting through the row', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({ sessions: workflowSessions() })
    const root: HTMLElement = mountWith(scripted)
    await vi.waitFor(() => expect(root.querySelector('.session-row__badge')).not.toBeNull())

    root.querySelector<HTMLButtonElement>('.session-row__badge')?.click()

    await vi.waitFor(() => expect(chatHeadingText(root)).toBe('orchestrator'))
    expect(tabButton(root, ORCHESTRATOR).getAttribute('aria-selected')).toBe('true')
  })

  it('shows the spawn chip on the folded row of Main, and jumps to the sub-agent tab without opening the row (114.b.D)', async () => {
    const scripted: ScriptedDesktopBridge = selectedWorkflow()
    scripted.script.historyEvents = {
      [MAIN]: [
        event({ sequence: 1, kind: 'tool_call', toolName: 'spawn_sub_agents' }),
        event({
          sequence: 2,
          kind: 'tool_result',
          toolName: 'spawn_sub_agents',
          toolOutput: JSON.stringify({ results: [{ task_id: 'lint', session_id: LINT, status: 'completed', answer: 'ok' }] })
        })
      ]
    }
    const root: HTMLElement = await openMainOf(scripted)
    const chip: HTMLButtonElement = await vi.waitFor(() => {
      const found: HTMLButtonElement | null = root.querySelector<HTMLButtonElement>('.spawn-chip[data-action="open-session-tab"]')
      if (found === null) throw new Error('no spawn chip yet')
      return found
    })
    const spawnRow: HTMLDetailsElement | null = chip.closest<HTMLDetailsElement>('details.tool')
    expect(chip.closest('summary')).not.toBeNull()
    expect(spawnRow?.open).toBe(false)
    expect(chip.textContent).toBe('sub-agent · lint-fixer · running →')

    const click: MouseEvent = new MouseEvent('click', { bubbles: true, cancelable: true })
    chip.dispatchEvent(click)

    expect(click.defaultPrevented).toBe(true)
    await vi.waitFor(() => expect(chatHeadingText(root)).toBe('lint-fixer'))
  })

  it('follows at most six sessions of a twelve-agent workflow on one node', async () => {
    const agents: SidebarSession[] = Array.from({ length: 12 }, (_: unknown, index: number): SidebarSession =>
      buildSidebarSession({
        sessionId: `20000000-0000-4000-8000-0000000000${String(index).padStart(2, '0')}`,
        label: `agent ${index}`,
        availability: 'headless',
        activity: 'working',
        parentSessionId: MAIN,
        sessionRole: 'sub_agent'
      })
    )
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [buildSidebarSession({ sessionId: MAIN, label: 'Refactor auth flow', availability: 'live' }), ...agents],
      preferences: { selectedSessionId: MAIN, sidebarWidthPx: 300 }
    })
    const root: HTMLElement = await openMainOf(scripted)

    await vi.waitFor(() => expect(scripted.openFollowCount()).toBe(MAX_CONCURRENT_FOLLOWS))
    expect(root.querySelector('[data-control="all-tabs"]')?.textContent).toBe('All 13 ▾')
    tabButton(root, agents[11].sessionId).click()
    await vi.waitFor(() => expect(scripted.openFollowSessionIds()).toContain(agents[11].sessionId))
    expect(scripted.openFollowCount()).toBe(MAX_CONCURRENT_FOLLOWS)
  })

  it('releases the follows of a remote node that drops', async () => {
    const remoteNode: NodeView = { ...buildLocalNodeView(), nodeId: REMOTE_NODE, kind: 'ssh', label: 'devbox', target: 'devbox' }
    const scripted: ScriptedDesktopBridge = createScriptedBridge({ sessions: workflowSessions({ nodeId: REMOTE_NODE }) })
    scripted.script.nodes = [buildLocalNodeView(), remoteNode]
    const root: HTMLElement = mountWith(scripted)
    const row: HTMLButtonElement | null = await vi.waitFor(() => {
      const found: HTMLButtonElement | null = root.querySelector<HTMLButtonElement>(`button[data-control="session"][data-session-id="${MAIN}"]`)
      expect(found).not.toBeNull()
      return found
    })
    row?.click()
    await vi.waitFor(() => expect(scripted.openFollowCount()).toBe(4))

    scripted.emitNodeStatus({ ...remoteNode, state: 'disconnected' })

    await vi.waitFor(() => expect(scripted.openFollowCount()).toBe(0))
  })

  it('shows no tab strip for a helper that sends no parent fields', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [
        buildSidebarSession({ sessionId: MAIN, label: 'Refactor auth flow', availability: 'live' }),
        buildSidebarSession({ sessionId: LINT, label: 'Other', availability: 'live' })
      ],
      preferences: { selectedSessionId: MAIN, sidebarWidthPx: 300 }
    })
    const root: HTMLElement = await openMainOf(scripted)

    expect(root.querySelector<HTMLElement>('.session-tabs')?.hidden).toBe(true)
    expect(root.querySelectorAll('li.session-row')).toHaveLength(2)
    expect(scripted.openFollowSessionIds()).toEqual([MAIN])
  })
})

describe('DesktopApp sidebar 40-day window (114.b.S2)', () => {
  const QUIET_ROOT: string = '10000000-0000-4000-8000-000000000007'
  const QUIET_CHILD: string = '10000000-0000-4000-8000-000000000008'
  /** 41 days before the scripted clock (SCRIPTED_NOW_MS, 2026-12-04T12:00Z). */
  const QUIET: string = '2026-10-24T12:00:00Z'

  function sessionsWithQuietRoot(): SidebarSession[] {
    return [
      ...workflowSessions(),
      buildSidebarSession({ sessionId: QUIET_ROOT, label: 'Old spike', availability: 'stopped', updatedAt: QUIET }),
      buildSidebarSession({ sessionId: QUIET_CHILD, label: 'old helper', availability: 'stopped', parentSessionId: MAIN, sessionRole: 'sub_agent', updatedAt: QUIET })
    ]
  }

  function rowSessionIds(root: HTMLElement): string[] {
    return [...root.querySelectorAll<HTMLElement>('li.session-row [data-control="session"]')].map((row: HTMLElement): string => row.dataset.sessionId ?? '')
  }

  it('drops a quiet root from the sidebar but keeps a quiet sub-agent as a tab of its recent root', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({ sessions: sessionsWithQuietRoot(), preferences: { selectedSessionId: MAIN, sidebarWidthPx: 300 } })
    const root: HTMLElement = await openMainOf(scripted)

    expect(rowSessionIds(root)).toEqual([MAIN])
    expect(root.querySelector('.side-note')?.textContent).toBe('1 older session not shown (no activity in 40 days).')
    await vi.waitFor(() => expect(tabIds(root, 0)).toContain(QUIET_CHILD))
  })

  it('keeps a quiet root in the sidebar while it is the selected session', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({ sessions: sessionsWithQuietRoot(), preferences: { selectedSessionId: QUIET_ROOT, sidebarWidthPx: 300 } })
    const root: HTMLElement = mountWith(scripted)

    await vi.waitFor(() => expect(chatHeadingText(root)).toBe('Old spike'))
    expect(rowSessionIds(root)).toEqual([MAIN, QUIET_ROOT])
    expect(root.querySelector('.side-note')).toBeNull()
  })
})
