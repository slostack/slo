import { describe, expect, it } from 'vitest'
import type { SessionRef, SidebarSession } from '../src/shared/contract'
import type { ChatEntry, ToolChatRow } from '../src/renderer/src/chat/chatTranscript'
import { spawnChipsByRowKey, spawnChipsFor, type SpawnChip } from '../src/renderer/src/session/spawnLinks'
import { tabStatusOf, type TabStatus } from '../src/renderer/src/session/sessionTabs'

/** 114 §5.7: a spawning tool row links to the child sessions it created. */

const MAIN: SessionRef = { nodeId: 'local', sessionId: '10000000-0000-4000-8000-000000000000' }
const FIRST: string = '20000000-0000-4000-8000-000000000000'
const SECOND: string = '30000000-0000-4000-8000-000000000000'
const THIRD: string = '40000000-0000-4000-8000-000000000000'
const STRANGER: string = '50000000-0000-4000-8000-000000000000'
const UNLISTED: string = '60000000-0000-4000-8000-000000000000'
/** The 64 KiB tool output cap of the helper, with its suffix (`dao.py:67`). */
const OUTPUT_CAP_CHARS: number = 65_536

function session({
  sessionId,
  parentSessionId = MAIN.sessionId,
  availability = 'live',
  activity = 'working'
}: {
  readonly sessionId: string
  readonly parentSessionId?: string | null
  readonly availability?: SidebarSession['availability']
  readonly activity?: SidebarSession['activity']
}): SidebarSession {
  return {
    sessionId,
    nodeId: 'local',
    label: `agent-${sessionId.slice(0, 1)}`,
    topicName: null,
    shortId: sessionId.slice(0, 8),
    projectPath: '/work',
    projectName: 'work',
    updatedAt: '2026-12-01T10:00:00Z',
    availability,
    activity,
    ownerKind: null,
    parentSessionId,
    sessionRole: 'sub_agent',
    hidden: false,
    hostedByThisDesktop: false
  }
}

const SESSIONS: readonly SidebarSession[] = [
  session({ sessionId: MAIN.sessionId, parentSessionId: null }),
  session({ sessionId: FIRST }),
  session({ sessionId: SECOND, availability: 'stopped' }),
  session({ sessionId: THIRD }),
  session({ sessionId: STRANGER, parentSessionId: THIRD })
]

function toolRow({
  toolName,
  output,
  state = 'done',
  key = 'row-1'
}: {
  readonly toolName: string
  readonly output: string | null
  readonly state?: ToolChatRow['state']
  readonly key?: string
}): ToolChatRow {
  return { kind: 'tool', key, toolCallId: key, toolName, inputPreview: null, output, errorMessage: null, state, fileChange: null }
}

function statusOf({ session: listed }: { readonly session: SidebarSession }): TabStatus {
  return tabStatusOf({ session: listed, lastTurnState: null })
}

function chipsFor(row: ToolChatRow, claimedChildIds: ReadonlySet<string> = new Set()): readonly SpawnChip[] {
  return spawnChipsFor({ row, sessions: SESSIONS, main: MAIN, claimedChildIds, statusOf })
}

function resultsOutput(sessionIds: readonly string[]): string {
  return JSON.stringify({
    results: sessionIds.map((sessionId: string, index: number) => ({ task_id: `task-${index}`, session_id: sessionId, status: 'completed', answer: 'ok' }))
  })
}

describe('spawnChipsFor', () => {
  it('gives one chip for the orchestrator of a launch_workflow handle', () => {
    const row: ToolChatRow = toolRow({ toolName: 'launch_workflow', output: JSON.stringify({ workflow_id: 'w1', orchestrator_session_id: FIRST, pid: 4 }) })

    expect(chipsFor(row)).toEqual([{ childSessionId: FIRST, label: 'agent-2', status: 'running', role: 'sub_agent' }])
  })

  it('gives one chip per result of a finished spawn_sub_agents call', () => {
    const chips: readonly SpawnChip[] = chipsFor(toolRow({ toolName: 'spawn_sub_agents', output: resultsOutput([FIRST, SECOND, THIRD]) }))

    expect(chips.map((chip: SpawnChip): string => chip.childSessionId)).toEqual([FIRST, SECOND, THIRD])
    expect(chips[1].status).toBe('stopped')
  })

  it('scans an output cut at 64 KiB and keeps only the results before the cut', () => {
    const full: string = JSON.stringify({
      results: [
        { task_id: 'a', session_id: FIRST, status: 'completed', answer: 'x'.repeat(40_000) },
        { task_id: 'b', session_id: SECOND, status: 'completed', answer: 'y'.repeat(40_000) },
        { task_id: 'c', session_id: THIRD, status: 'completed', answer: 'z'.repeat(40_000) }
      ]
    })
    const cut: string = `${full.slice(0, OUTPUT_CAP_CHARS)}\n… [output truncated]`

    expect(chipsFor(toolRow({ toolName: 'spawn_sub_agents', output: cut })).map((chip: SpawnChip): string => chip.childSessionId)).toEqual([FIRST, SECOND])
  })

  it('ignores a scanned id that is not a listed child of Main', () => {
    const cut: string = `{"results":[{"session_id":"${STRANGER}","answer":"${'q'.repeat(10)}`

    expect(chipsFor(toolRow({ toolName: 'spawn_sub_agents', output: cut }))).toEqual([])
  })

  it('gives no chip for an error answer or another tool', () => {
    expect(chipsFor(toolRow({ toolName: 'spawn_sub_agents', output: JSON.stringify({ error: 'Invalid task definition' }) }))).toEqual([])
    expect(chipsFor(toolRow({ toolName: 'edit', output: resultsOutput([FIRST]) }))).toEqual([])
  })

  it('gives one aggregate chip for the running children of Main while the call runs, opening the first', () => {
    const chips: readonly SpawnChip[] = chipsFor(toolRow({ toolName: 'spawn_sub_agents', output: null, state: 'running' }))

    expect(chips).toEqual([{ childSessionId: FIRST, label: 'sub-agents · 2 running', status: 'running', role: null }])
  })

  it('does not repeat children claimed by earlier spawn rows', () => {
    const claimed: ReadonlySet<string> = new Set([FIRST])

    expect(chipsFor(toolRow({ toolName: 'spawn_sub_agents', output: null, state: 'running' }), claimed)).toEqual([
      { childSessionId: THIRD, label: 'sub-agents · 1 running', status: 'running', role: null }
    ])
    expect(chipsFor(toolRow({ toolName: 'spawn_sub_agents', output: resultsOutput([FIRST, SECOND]) }), claimed).map((chip) => chip.childSessionId)).toEqual([SECOND])
  })

  it('marks a child the list does not show as not listed, labelled by its task id', () => {
    expect(chipsFor(toolRow({ toolName: 'spawn_sub_agents', output: resultsOutput([UNLISTED]) }))).toEqual([
      { childSessionId: UNLISTED, label: 'task-0', status: 'not_listed', role: null }
    ])
  })
})

describe('spawnChipsByRowKey', () => {
  it('lets a finished row claim its children before a later running row counts them', () => {
    const finished: ToolChatRow = toolRow({ toolName: 'spawn_sub_agents', output: resultsOutput([FIRST]), key: 'row-1' })
    const running: ToolChatRow = toolRow({ toolName: 'spawn_sub_agents', output: null, state: 'running', key: 'row-2' })
    const entries: ChatEntry[] = [
      { kind: 'assistant', key: 't1', turnId: 't1', state: 'completed', failureMessage: null, blocks: [finished] },
      { kind: 'assistant', key: 't2', turnId: 't2', state: 'open', failureMessage: null, blocks: [running] }
    ]

    const byRowKey: ReadonlyMap<string, readonly SpawnChip[]> = spawnChipsByRowKey({ entries, sessions: SESSIONS, main: MAIN, statusOf })

    expect(byRowKey.get('row-1')?.map((chip) => chip.childSessionId)).toEqual([FIRST])
    expect(byRowKey.get('row-2')).toEqual([{ childSessionId: THIRD, label: 'sub-agents · 1 running', status: 'running', role: null }])
  })
})
