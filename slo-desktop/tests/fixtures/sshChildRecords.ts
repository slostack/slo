import { existsSync, readFileSync } from 'node:fs'

/**
 * Reads the record file that `fake-ssh.mjs` writes when `FAKE_SSH_RECORD` is set (113.a.2.11 §5). A start record
 * names the child's process id and whether it is the capability probe or the helper. An end record names the
 * same process id when that process exits.
 */

export type SshChildRole = 'probe' | 'helper'

export type SshChildEvent =
  | { readonly event: 'start'; readonly pid: number; readonly role: SshChildRole }
  | { readonly event: 'end'; readonly pid: number }

/** The start and end events of every fake ssh child, in the order they were recorded. Other records are skipped. */
export function readSshChildEvents({ recordPath }: { readonly recordPath: string }): SshChildEvent[] {
  if (!existsSync(recordPath)) return []
  return readFileSync(recordPath, 'utf8')
    .split('\n')
    .filter((line: string): boolean => line !== '')
    .map((line: string): unknown => JSON.parse(line))
    .filter(isSshChildEvent)
}

/** The roles of the children that started, in start order. */
export function startedRoles({ recordPath }: { readonly recordPath: string }): SshChildRole[] {
  return readSshChildEvents({ recordPath }).flatMap((childEvent: SshChildEvent): SshChildRole[] =>
    childEvent.event === 'start' ? [childEvent.role] : []
  )
}

/** The process ids of the children that started, in start order. */
export function startedPids({ recordPath }: { readonly recordPath: string }): number[] {
  return readSshChildEvents({ recordPath }).flatMap((childEvent: SshChildEvent): number[] =>
    childEvent.event === 'start' ? [childEvent.pid] : []
  )
}

/**
 * The largest number of fake ssh children alive at the same time. A child is alive from its start record to its
 * end record. The records are appended in the order the events happen, so the file order is the timeline.
 */
export function maxConcurrentSshChildren({ recordPath }: { readonly recordPath: string }): number {
  let aliveCount: number = 0
  let maxAliveCount: number = 0
  for (const childEvent of readSshChildEvents({ recordPath })) {
    aliveCount += childEvent.event === 'start' ? 1 : -1
    maxAliveCount = Math.max(maxAliveCount, aliveCount)
  }
  return maxAliveCount
}

/** True while the operating system still has a process with this id. A zombie that is not reaped yet counts as alive. */
export function isProcessAlive({ pid }: { readonly pid: number }): boolean {
  try {
    process.kill(pid, 0)
    return true
  } catch {
    return false
  }
}

function isSshChildEvent(value: unknown): value is SshChildEvent {
  if (typeof value !== 'object' || value === null || !('event' in value)) return false
  if (value.event === 'end') return 'pid' in value && typeof value.pid === 'number'
  if (value.event === 'start') return 'pid' in value && typeof value.pid === 'number' && 'role' in value
  return false
}
