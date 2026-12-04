import { SessionIdSchema, type SessionRef, type SessionRole, type SidebarSession } from '../../../shared/contract'
import type { ChatBlock, ChatEntry, ToolChatRow } from '../chat/chatTranscript'
import { isSessionInProgress } from '../sidebar/sessionVisibility'
import type { TabStatus } from './sessionTabs'

/**
 * Links from a spawning tool row to the child sessions it created (114 §5.7, decision D11). Pure.
 *
 * Exact links come only from a finished tool result: a child's session.json names its parent but no task or
 * tool call. While `spawn_sub_agents` runs, one aggregate chip stands for Main's running children.
 */

export interface SpawnChip {
  readonly childSessionId: string
  /** The child's label from the list; falls back to the task id, then to "sub-agent". */
  readonly label: string
  readonly status: TabStatus | 'not_listed'
  /** The listed child's role, for the chip's tag (114.b.D). Null for the aggregate chip and a child not listed. */
  readonly role: SessionRole | null
}

export interface SpawnChipContext {
  /** Every listed session; only those on Main's node are read. */
  readonly sessions: readonly SidebarSession[]
  /** The session whose transcript holds the row. */
  readonly main: SessionRef
  readonly statusOf: (input: { readonly session: SidebarSession }) => TabStatus
}

const LAUNCH_WORKFLOW_TOOL: string = 'launch_workflow'
const SPAWN_SUB_AGENTS_TOOL: string = 'spawn_sub_agents'
const FALLBACK_LABEL: string = 'sub-agent'
/** Finds result session ids in an output cut before its JSON closed. */
const SESSION_ID_PATTERN: RegExp = /"session_id"\s*:\s*"([0-9a-f-]{36})"/g

/** A child named by a finished tool result. */
interface NamedChild {
  readonly sessionId: string
  readonly taskId: string | null
}

/**
 * The chips of one tool row.
 *
 * @param {object} input - The row, the list, Main and the ids earlier rows already claimed.
 * @param {ToolChatRow} input.row - The tool row.
 * @param {ReadonlySet<string>} input.claimedChildIds - Child ids claimed by earlier finished spawn rows of the transcript; never repeated.
 * @returns {readonly SpawnChip[]} The chips, in result order. Empty for any other tool or an error answer.
 */
export function spawnChipsFor({
  row,
  claimedChildIds,
  ...context
}: SpawnChipContext & { readonly row: ToolChatRow; readonly claimedChildIds: ReadonlySet<string> }): readonly SpawnChip[] {
  if (row.toolName !== LAUNCH_WORKFLOW_TOOL && row.toolName !== SPAWN_SUB_AGENTS_TOOL) return []
  if (row.state === 'running') return row.toolName === SPAWN_SUB_AGENTS_TOOL ? aggregateChipFor({ context, claimedChildIds }) : []
  return namedChildrenOf({ row, context })
    .filter((child: NamedChild): boolean => !claimedChildIds.has(child.sessionId))
    .map((child: NamedChild): SpawnChip => exactChipFor({ child, context }))
}

/**
 * The chips of every tool row of a transcript, in order, each finished row claiming its children first.
 *
 * @param {object} input - The transcript's entries and the chip context.
 * @param {readonly ChatEntry[]} input.entries - The entries of the transcript that holds the rows.
 * @returns {ReadonlyMap<string, readonly SpawnChip[]>} Chips by tool row key; rows without chips are absent.
 */
export function spawnChipsByRowKey({
  entries,
  ...context
}: SpawnChipContext & { readonly entries: readonly ChatEntry[] }): ReadonlyMap<string, readonly SpawnChip[]> {
  const chipsByRowKey: Map<string, readonly SpawnChip[]> = new Map()
  const claimedChildIds: Set<string> = new Set()
  for (const row of toolRowsOf({ entries })) {
    const chips: readonly SpawnChip[] = spawnChipsFor({ row, claimedChildIds, ...context })
    if (chips.length === 0) continue
    chipsByRowKey.set(row.key, chips)
    if (row.state !== 'running') for (const chip of chips) claimedChildIds.add(chip.childSessionId)
  }
  return chipsByRowKey
}

function toolRowsOf({ entries }: { readonly entries: readonly ChatEntry[] }): ToolChatRow[] {
  return entries.flatMap((entry: ChatEntry): ToolChatRow[] =>
    entry.kind === 'assistant' ? entry.blocks.filter((block: ChatBlock): block is ToolChatRow => block.kind === 'tool') : []
  )
}

/** The listed sessions on Main's node whose parent is Main. */
function childrenOfMain({ context }: { readonly context: SpawnChipContext }): SidebarSession[] {
  return context.sessions.filter(
    (session: SidebarSession): boolean => session.nodeId === context.main.nodeId && session.parentSessionId === context.main.sessionId
  )
}

function aggregateChipFor({
  context,
  claimedChildIds
}: {
  readonly context: SpawnChipContext
  readonly claimedChildIds: ReadonlySet<string>
}): SpawnChip[] {
  const running: SidebarSession[] = childrenOfMain({ context }).filter(
    (session: SidebarSession): boolean => isSessionInProgress({ session }) && !claimedChildIds.has(session.sessionId)
  )
  if (running.length === 0) return []
  return [{ childSessionId: running[0].sessionId, label: `sub-agents · ${running.length} running`, status: 'running', role: null }]
}

function exactChipFor({ child, context }: { readonly child: NamedChild; readonly context: SpawnChipContext }): SpawnChip {
  const listed: SidebarSession | undefined = context.sessions.find(
    (session: SidebarSession): boolean => session.nodeId === context.main.nodeId && session.sessionId === child.sessionId
  )
  if (listed === undefined) return { childSessionId: child.sessionId, label: child.taskId ?? FALLBACK_LABEL, status: 'not_listed', role: null }
  return { childSessionId: child.sessionId, label: listed.label, status: context.statusOf({ session: listed }), role: listed.sessionRole }
}

/** The children a finished result names. An output that does not parse is scanned, keeping only listed children of Main. */
function namedChildrenOf({ row, context }: { readonly row: ToolChatRow; readonly context: SpawnChipContext }): NamedChild[] {
  if (row.output === null) return []
  const parsed: unknown = parseJson({ text: row.output })
  if (parsed === undefined) return row.toolName === SPAWN_SUB_AGENTS_TOOL ? scanChildren({ output: row.output, context }) : []
  return row.toolName === LAUNCH_WORKFLOW_TOOL ? orchestratorOf({ handle: parsed }) : resultChildrenOf({ answer: parsed })
}

function orchestratorOf({ handle }: { readonly handle: unknown }): NamedChild[] {
  const sessionId: string | null = sessionIdOf({ value: recordField({ value: handle, field: 'orchestrator_session_id' }) })
  return sessionId === null ? [] : [{ sessionId, taskId: null }]
}

function resultChildrenOf({ answer }: { readonly answer: unknown }): NamedChild[] {
  const results: unknown = recordField({ value: answer, field: 'results' })
  if (!Array.isArray(results)) return []
  return results.flatMap((result: unknown): NamedChild[] => {
    const sessionId: string | null = sessionIdOf({ value: recordField({ value: result, field: 'session_id' }) })
    const taskId: unknown = recordField({ value: result, field: 'task_id' })
    return sessionId === null ? [] : [{ sessionId, taskId: typeof taskId === 'string' ? taskId : null }]
  })
}

function scanChildren({ output, context }: { readonly output: string; readonly context: SpawnChipContext }): NamedChild[] {
  const childIds: ReadonlySet<string> = new Set(childrenOfMain({ context }).map((session: SidebarSession): string => session.sessionId))
  const scannedIds: string[] = [...output.matchAll(SESSION_ID_PATTERN)].map((match: RegExpMatchArray): string => match[1])
  return [...new Set(scannedIds)]
    .filter((sessionId: string): boolean => childIds.has(sessionId))
    .map((sessionId: string): NamedChild => ({ sessionId, taskId: null }))
}

function parseJson({ text }: { readonly text: string }): unknown {
  try {
    return JSON.parse(text) as unknown
  } catch {
    return undefined
  }
}

function recordField({ value, field }: { readonly value: unknown; readonly field: string }): unknown {
  return typeof value === 'object' && value !== null && !Array.isArray(value) ? (value as Record<string, unknown>)[field] : undefined
}

function sessionIdOf({ value }: { readonly value: unknown }): string | null {
  return SessionIdSchema.safeParse(value).success ? (value as string) : null
}
