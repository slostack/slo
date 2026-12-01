import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  CAPABILITY_PROBE_KILL_AFTER_MS,
  CAPABILITY_STDOUT_MAX_CHARS,
  CapabilityProbe,
  type CapabilityProbeOptions,
  type CapabilityProbeResult
} from '../src/main/nodes/capabilityProbe'
import type { ProcessCommand } from '../src/main/process/lineProcess'
import { isProcessAlive } from './fixtures/sshChildRecords'

/** Real child processes: each probe runs a one-line `node -e` script, as the capability probe runs `slo`. */
const SLEEP_FOREVER_SCRIPT: string = 'setInterval(() => {}, 60_000)'

/** Starts a probe and resolves with the one result it reports. */
function runProbe({
  command,
  timeoutMs,
  onStderr
}: {
  readonly command: ProcessCommand
  readonly timeoutMs: number
  readonly onStderr?: (chunk: string) => void
}): Promise<CapabilityProbeResult> {
  return new Promise<CapabilityProbeResult>((resolve: (result: CapabilityProbeResult) => void): void => {
    const options: CapabilityProbeOptions = { command, timeoutMs, onStderr, onExit: resolve }
    new CapabilityProbe(options).start()
  })
}

afterEach(() => {
  vi.restoreAllMocks()
})

describe('CapabilityProbe (113.a.2.11 §5)', () => {
  it('WHEN the child prints 1 and exits 0 THEN the result carries exit 0, the stdout and no timeout', async () => {
    const result: CapabilityProbeResult = await runProbe({
      command: { executable: process.execPath, args: ['-e', "process.stdout.write('1\\n')"] },
      timeoutMs: 5_000
    })

    expect(result).toEqual({ exit: { code: 0, spawnErrorCode: null }, stdout: '1\n', timedOut: false })
  })

  it('WHEN the child runs past the timeout THEN it is killed, the result says timedOut and the process is gone', async () => {
    vi.spyOn(console, 'error').mockImplementation((): void => undefined)
    const result: CapabilityProbeResult = await runProbe({
      command: {
        executable: process.execPath,
        args: ['-e', `process.stdout.write(String(process.pid) + '\\n'); ${SLEEP_FOREVER_SCRIPT}`]
      },
      timeoutMs: 300
    })

    expect(result.timedOut).toBe(true)
    expect(result.exit.code).toBeNull()
    const childPid: number = Number(result.stdout.trim())
    expect(Number.isInteger(childPid)).toBe(true)
    await vi.waitFor((): void => {
      expect(isProcessAlive({ pid: childPid })).toBe(false)
    })
  })

  it('WHEN the executable does not exist THEN the result carries the ENOENT spawn error and no stdout', async () => {
    vi.spyOn(console, 'error').mockImplementation((): void => undefined)

    const result: CapabilityProbeResult = await runProbe({
      command: { executable: '/nonexistent/slo-capability-probe-binary', args: [] },
      timeoutMs: 5_000
    })

    expect(result).toEqual({ exit: { code: null, spawnErrorCode: 'ENOENT' }, stdout: '', timedOut: false })
  })

  it('WHEN stdout is longer than the kept limit THEN only its first characters are kept, so it cannot read as 1', async () => {
    const result: CapabilityProbeResult = await runProbe({
      command: { executable: process.execPath, args: ['-e', `process.stdout.write('1'.repeat(500))`] },
      timeoutMs: 5_000
    })

    expect(result.stdout).toBe('1'.repeat(CAPABILITY_STDOUT_MAX_CHARS))
  })

  it('WHEN stderr is written THEN onStderr receives it, and the probe still reports its result', async () => {
    vi.spyOn(console, 'error').mockImplementation((): void => undefined)
    const stderrChunks: string[] = []

    const result: CapabilityProbeResult = await runProbe({
      command: { executable: process.execPath, args: ['-e', "process.stderr.write('warning\\n'); process.exit(2)"] },
      timeoutMs: 5_000,
      onStderr: (chunk: string): void => {
        stderrChunks.push(chunk)
      }
    })

    expect(stderrChunks.join('')).toContain('warning')
    expect(result.exit).toEqual({ code: 2, spawnErrorCode: null })
  })

  it('WHEN stop is called on a probe that has not exited THEN it resolves after the child exits and onExit runs once', async () => {
    const results: CapabilityProbeResult[] = []
    const probe: CapabilityProbe = new CapabilityProbe({
      command: { executable: process.execPath, args: ['-e', SLEEP_FOREVER_SCRIPT] },
      timeoutMs: 60_000,
      onExit: (result: CapabilityProbeResult): void => {
        results.push(result)
      }
    })
    probe.start()

    await probe.stop()

    expect(results).toEqual([{ exit: { code: null, spawnErrorCode: null }, stdout: '', timedOut: false }])
  })

  it('WHEN the child ignores SIGTERM and runs past the timeout THEN it is killed with SIGKILL and the process is gone', async () => {
    vi.spyOn(console, 'error').mockImplementation((): void => undefined)
    const startedAtMs: number = Date.now()

    const result: CapabilityProbeResult = await runProbe({
      command: {
        executable: process.execPath,
        args: [
          '-e',
          `process.on('SIGTERM', () => {}); process.stdout.write(String(process.pid) + '\\n'); ${SLEEP_FOREVER_SCRIPT}`
        ]
      },
      timeoutMs: 300
    })

    expect(result.timedOut).toBe(true)
    expect(result.exit).toEqual({ code: null, spawnErrorCode: null })
    // SIGTERM did not end it, so the exit came only after the SIGKILL that follows.
    expect(Date.now() - startedAtMs).toBeGreaterThanOrEqual(300 + CAPABILITY_PROBE_KILL_AFTER_MS - 50)
    const childPid: number = Number(result.stdout.trim())
    expect(Number.isInteger(childPid)).toBe(true)
    expect(isProcessAlive({ pid: childPid })).toBe(false)
  })

  it('WHEN stop is called on a probe that was never started THEN it resolves and reports nothing', async () => {
    const results: CapabilityProbeResult[] = []
    const probe: CapabilityProbe = new CapabilityProbe({
      command: { executable: process.execPath, args: ['-e', SLEEP_FOREVER_SCRIPT] },
      timeoutMs: 60_000,
      onExit: (result: CapabilityProbeResult): void => {
        results.push(result)
      }
    })

    await probe.stop()

    expect(results).toEqual([])
  })

  it('WHEN stop is called after the executable failed to start THEN it resolves and the result was reported once', async () => {
    vi.spyOn(console, 'error').mockImplementation((): void => undefined)
    const results: CapabilityProbeResult[] = []
    const probe: CapabilityProbe = new CapabilityProbe({
      command: { executable: '/nonexistent/slo-capability-probe-binary', args: [] },
      timeoutMs: 60_000,
      onExit: (result: CapabilityProbeResult): void => {
        results.push(result)
      }
    })
    probe.start()
    await vi.waitFor((): void => {
      expect(results).toHaveLength(1)
    })

    await probe.stop()

    expect(results).toEqual([{ exit: { code: null, spawnErrorCode: 'ENOENT' }, stdout: '', timedOut: false }])
  })
})
