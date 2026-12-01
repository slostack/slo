import { existsSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { HelperCommand } from '../src/main/helper/sloHelperProcess'
import {
  SessionHostSupervisor,
  type HostStartInput,
  type HostStartOutcome,
  type SessionHostTimings
} from '../src/main/sessionHost/sessionHostSupervisor'
import type { HostStoppedNotice } from '../src/shared/contract'

const FAKE_HOST_PATH = fileURLToPath(new URL('./fixtures/fake-session-host.mjs', import.meta.url))
const RESUMED_SESSION_ID = '6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f'
const OTHER_SESSION_ID = '0d9c8b7a-6f5e-4d3c-8b2a-1f0e9d8c7b6a'
const NEW_SESSION_ID = '2b7e1f0a-9c3d-4e5f-8a6b-7c8d9e0f1a2b'
const DEFAULT_TIMINGS: SessionHostTimings = { startTimeoutMs: 5_000, shutdownGraceMs: 2_000, terminateGraceMs: 1_000 }

type FakeScenario =
  | 'ready'
  | 'ready-ignores-stdin-eof'
  | 'honors-sigterm'
  | 'ignores-sigterm'
  | 'ready-then-crash'
  | 'owned-elsewhere'
  | 'failed'
  | 'report-invocation'
  | 'exit-before-ready'
  | 'silent'

interface HostHarness {
  readonly supervisor: SessionHostSupervisor
  readonly notices: HostStoppedNotice[]
  readonly logPath: string
  readonly workdir: string
}

const supervisors: SessionHostSupervisor[] = []
const temporaryDirectories: string[] = []

function createHarness(input: {
  readonly scenario: FakeScenario
  readonly timings?: Partial<SessionHostTimings>
}): HostHarness {
  const workdir: string = mkdtempSync(join(tmpdir(), 'slo-session-host-test-'))
  temporaryDirectories.push(workdir)
  const logPath: string = join(workdir, 'events.log')
  const notices: HostStoppedNotice[] = []
  const command: HelperCommand = { executable: process.execPath, args: [FAKE_HOST_PATH, input.scenario, logPath] }
  const supervisor = new SessionHostSupervisor({
    command,
    timings: { ...DEFAULT_TIMINGS, ...input.timings },
    onHostStopped: (notice: HostStoppedNotice): void => {
      notices.push(notice)
    }
  })
  supervisors.push(supervisor)
  return { supervisor, notices, logPath, workdir }
}

function resumeInput(input: { readonly workdir: string; readonly sessionId?: string }): HostStartInput {
  return { mode: 'resume', sessionId: input.sessionId ?? RESUMED_SESSION_ID, workdir: input.workdir }
}

function newSessionInput(input: { readonly workdir: string }): HostStartInput {
  return { mode: 'new', workdir: input.workdir }
}

/** The events a fake host appended to its log, in order. Empty before the first spawn. */
function readEvents(logPath: string): string[] {
  if (!existsSync(logPath)) return []
  return readFileSync(logPath, 'utf8')
    .split('\n')
    .filter((line: string): boolean => line !== '')
}

function readFailedMessage(outcome: HostStartOutcome): string {
  if (outcome.outcome !== 'failed') throw new Error(`expected a failed outcome, got ${outcome.outcome}`)
  return outcome.message
}

afterEach(async () => {
  await Promise.all(supervisors.splice(0).map((supervisor: SessionHostSupervisor) => supervisor.stopAll()))
  temporaryDirectories.splice(0).forEach((directory: string) => {
    rmSync(directory, { recursive: true, force: true })
  })
})

describe('SessionHostSupervisor', () => {
  it('returns ready with the id from the frame when a new session host reports ready', async () => {
    const harness = createHarness({ scenario: 'ready' })

    const outcome = await harness.supervisor.start(newSessionInput({ workdir: harness.workdir }))

    expect(outcome).toEqual({ outcome: 'ready', sessionId: NEW_SESSION_ID })
    expect(harness.supervisor.hostedSessionIds()).toEqual(new Set([NEW_SESSION_ID]))
  })

  it('returns the first call promise and spawns one host when two resume starts for a session arrive together', async () => {
    const harness = createHarness({ scenario: 'ready' })
    const input: HostStartInput = resumeInput({ workdir: harness.workdir })

    const first = harness.supervisor.start(input)
    const second = harness.supervisor.start(input)

    expect(second).toBe(first)
    expect(await first).toEqual({ outcome: 'ready', sessionId: RESUMED_SESSION_ID })
    expect(readEvents(harness.logPath).filter((event: string): boolean => event === 'spawn')).toHaveLength(1)
  })

  it('returns owned_elsewhere and hosts nothing when another process owns the session', async () => {
    const harness = createHarness({ scenario: 'owned-elsewhere' })

    const outcome = await harness.supervisor.start(resumeInput({ workdir: harness.workdir }))

    expect(outcome).toEqual({ outcome: 'owned_elsewhere', sessionId: RESUMED_SESSION_ID })
    expect(harness.supervisor.hostedSessionIds()).toEqual(new Set())
    expect(harness.notices).toEqual([])
  })

  it('returns the code and message from a failed frame when the host cannot start the session', async () => {
    const harness = createHarness({ scenario: 'failed' })

    const outcome = await harness.supervisor.start(newSessionInput({ workdir: harness.workdir }))

    expect(outcome).toEqual({
      outcome: 'failed',
      code: 'session_build_failed',
      message: 'Session could not be built.'
    })
  })

  it('returns host_exited when the host exits before it sends any frame', async () => {
    const harness = createHarness({ scenario: 'exit-before-ready' })

    const outcome = await harness.supervisor.start(newSessionInput({ workdir: harness.workdir }))

    expect(outcome).toMatchObject({ outcome: 'failed', code: 'host_exited' })
    expect(harness.supervisor.hostedSessionIds()).toEqual(new Set())
  })

  it('returns host_timeout and kills the host when it sends no frame within the start timeout', async () => {
    const harness = createHarness({ scenario: 'silent', timings: { startTimeoutMs: 300 } })

    const outcome = await harness.supervisor.start(newSessionInput({ workdir: harness.workdir }))

    expect(outcome).toMatchObject({ outcome: 'failed', code: 'host_timeout' })
    await vi.waitFor(() => expect(readEvents(harness.logPath)).toContain('sigterm'), { timeout: 5_000 })
    expect(harness.notices).toEqual([])
  })

  it('reports the session as crashed when a hosted session exits without a stop request', async () => {
    const harness = createHarness({ scenario: 'ready-then-crash' })
    await harness.supervisor.start(resumeInput({ workdir: harness.workdir }))

    await vi.waitFor(
      () => expect(harness.notices).toEqual([{ sessionId: RESUMED_SESSION_ID, reason: 'crashed' }]),
      { timeout: 5_000 }
    )
    expect(harness.supervisor.hostedSessionIds()).toEqual(new Set())
  })

  it('sends a shutdown frame on stop and reports no crash when the host exits as asked', async () => {
    const harness = createHarness({ scenario: 'ready-ignores-stdin-eof' })
    await harness.supervisor.start(resumeInput({ workdir: harness.workdir }))

    await harness.supervisor.stop({ sessionId: RESUMED_SESSION_ID })

    expect(readEvents(harness.logPath)).toEqual(['spawn', 'shutdown-frame'])
    expect(harness.notices).toEqual([])
    expect(harness.supervisor.hostedSessionIds()).toEqual(new Set())
  })

  it('escalates to SIGTERM when the host ignores the shutdown frame', async () => {
    const harness = createHarness({
      scenario: 'honors-sigterm',
      timings: { shutdownGraceMs: 300, terminateGraceMs: 2_000 }
    })
    await harness.supervisor.start(resumeInput({ workdir: harness.workdir }))
    const stopStartedAt: number = Date.now()

    await harness.supervisor.stop({ sessionId: RESUMED_SESSION_ID })

    expect(readEvents(harness.logPath)).toContain('sigterm')
    expect(Date.now() - stopStartedAt).toBeLessThan(300 + 2_000)
    expect(harness.notices).toEqual([])
  })

  it('escalates to SIGKILL when the host ignores both the shutdown frame and SIGTERM', async () => {
    const harness = createHarness({
      scenario: 'ignores-sigterm',
      timings: { shutdownGraceMs: 200, terminateGraceMs: 300 }
    })
    await harness.supervisor.start(resumeInput({ workdir: harness.workdir }))
    const stopStartedAt: number = Date.now()

    await harness.supervisor.stop({ sessionId: RESUMED_SESSION_ID })

    expect(readEvents(harness.logPath)).toContain('sigterm')
    expect(Date.now() - stopStartedAt).toBeGreaterThanOrEqual(450)
    expect(harness.supervisor.hostedSessionIds()).toEqual(new Set())
  })

  it('stops every hosted session when stopAll runs', async () => {
    const harness = createHarness({ scenario: 'ready' })
    await Promise.all([
      harness.supervisor.start(resumeInput({ workdir: harness.workdir })),
      harness.supervisor.start(resumeInput({ workdir: harness.workdir, sessionId: OTHER_SESSION_ID }))
    ])
    expect(harness.supervisor.hostedSessionIds()).toEqual(new Set([RESUMED_SESSION_ID, OTHER_SESSION_ID]))

    await harness.supervisor.stopAll()

    expect(readEvents(harness.logPath).filter((event: string): boolean => event === 'shutdown-frame')).toHaveLength(2)
    expect(harness.supervisor.hostedSessionIds()).toEqual(new Set())
    expect(harness.notices).toEqual([])
  })

  it('returns workdir_invalid and spawns nothing when the folder is relative, missing or a file', async () => {
    const harness = createHarness({ scenario: 'ready' })
    const filePath: string = join(harness.workdir, 'not-a-folder.txt')
    writeFileSync(filePath, 'file')

    const outcomes: HostStartOutcome[] = await Promise.all([
      harness.supervisor.start(newSessionInput({ workdir: 'relative/project' })),
      harness.supervisor.start(newSessionInput({ workdir: join(harness.workdir, 'missing') })),
      harness.supervisor.start(newSessionInput({ workdir: filePath }))
    ])

    expect(outcomes.map((outcome: HostStartOutcome) => outcome.outcome)).toEqual(['failed', 'failed', 'failed'])
    expect(outcomes.every((outcome: HostStartOutcome) => outcome.outcome === 'failed' && outcome.code === 'workdir_invalid')).toBe(true)
    expect(existsSync(harness.logPath)).toBe(false)
  })

  // The host runs in the desktop's own folder, as the helper does, so a cwd-sensitive `slo` (a pyenv
  // shim reading `.python-version`) resolves to the same Slo for both. The host enters `--workdir` itself.
  it('starts the host with the session-host arguments from the desktop folder when resuming', async () => {
    const harness = createHarness({ scenario: 'report-invocation' })

    const outcome = await harness.supervisor.start(resumeInput({ workdir: harness.workdir }))

    const reported = JSON.parse(readFailedMessage(outcome)) as { argv: string[]; cwd: string }
    expect(reported.argv).toEqual(['session-host', '--workdir', harness.workdir, '--resume', RESUMED_SESSION_ID])
    expect(reported.cwd).toBe(realpathSync(process.cwd()))
  })

  it('starts a new session host without a resume argument', async () => {
    const harness = createHarness({ scenario: 'report-invocation' })

    const outcome = await harness.supervisor.start(newSessionInput({ workdir: harness.workdir }))

    const reported = JSON.parse(readFailedMessage(outcome)) as { argv: string[] }
    expect(reported.argv).toEqual(['session-host', '--workdir', harness.workdir])
  })
})
