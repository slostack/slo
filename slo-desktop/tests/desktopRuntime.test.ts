import { existsSync, mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { CatalogDatabase } from '../src/main/catalog/catalogDatabase'
import { createDesktopRuntime, type DesktopRuntime, type DesktopRuntimeOptions } from '../src/main/desktopRuntime'
import { RemoteNodeCatalog } from '../src/main/nodes/remoteNodeCatalog'
import type { RemoteNodeTimings } from '../src/main/nodes/remoteNodeConnection'
import type { ProcessCommand } from '../src/main/process/lineProcess'
import type { NodeView } from '../src/shared/contract'

/** Shutdown runs every step in order even when an earlier step fails (113.a.2.4 §7.5, 113.a.2.9 §8). */

const FAKE_SSH: ProcessCommand = {
  executable: process.execPath,
  args: [fileURLToPath(new URL('./fixtures/fake-ssh.mjs', import.meta.url))]
}
/** Short probes and retries, so the connection finishes in about a second. */
const SHORT_TIMINGS: RemoteNodeTimings = { probeTimeoutMs: 1_500, sessionPollMs: 100, reconnectDelaysMs: [100, 200] }
const WAIT_OPTIONS = { timeout: 5_000, interval: 20 }

describe('DesktopRuntime.close', () => {
  let directory: string

  beforeEach(() => {
    directory = mkdtempSync(join(tmpdir(), 'desktop-runtime-'))
  })

  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllEnvs()
    rmSync(directory, { recursive: true, force: true })
  })

  function buildRuntime(overrides: Partial<DesktopRuntimeOptions> = {}): DesktopRuntime {
    return createDesktopRuntime({
      catalogFilePath: join(directory, 'desktop.db'),
      onHelperEvent: () => undefined,
      onHelperExit: () => undefined,
      onHostStopped: () => undefined,
      onNodeStatus: () => undefined,
      localStatus: () => 'offline',
      ...overrides
    })
  }

  it('still stops the helper and closes the catalog when stopping a session host fails', async () => {
    const runtime: DesktopRuntime = buildRuntime()
    vi.spyOn(runtime.hosts, 'stopAll').mockRejectedValue(new Error('host did not stop'))
    const helperStop = vi.spyOn(runtime.helper, 'stop')
    const databaseClose = vi.spyOn(CatalogDatabase.prototype, 'close')

    await expect(runtime.close()).rejects.toThrow('host did not stop')

    expect(helperStop).toHaveBeenCalledTimes(1)
    expect(databaseClose).toHaveBeenCalledTimes(1)
  })

  it('still closes the catalog when stopping the helper fails', async () => {
    const runtime: DesktopRuntime = buildRuntime()
    vi.spyOn(runtime.helper, 'stop').mockRejectedValue(new Error('helper did not stop'))
    const databaseClose = vi.spyOn(CatalogDatabase.prototype, 'close')

    await expect(runtime.close()).rejects.toThrow('helper did not stop')

    expect(databaseClose).toHaveBeenCalledTimes(1)
  })
})

describe('DesktopRuntime remote nodes (113.a.2.9 §5.2, §8, A12)', () => {
  let directory: string

  beforeEach(() => {
    directory = mkdtempSync(join(tmpdir(), 'desktop-runtime-nodes-'))
  })

  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllEnvs()
    rmSync(directory, { recursive: true, force: true })
  })

  /** Saves one node in the catalog file, as an earlier launch did, and closes the file again. */
  function saveNodeBeforeLaunch({ sshHost }: { readonly sshHost: string }): void {
    const database: CatalogDatabase = CatalogDatabase.open({ filePath: join(directory, 'desktop.db') })
    try {
      new RemoteNodeCatalog({ database, clock: (): Date => new Date('2026-11-29T10:00:00.000Z') }).add({
        label: 'devbox',
        sshHost,
        sshPort: null,
        sshUser: null,
        identityFile: null,
        sloPath: null
      })
    } finally {
      database.close()
    }
  }

  function buildRuntime({ statuses }: { readonly statuses: NodeView[] }): DesktopRuntime {
    return createDesktopRuntime({
      catalogFilePath: join(directory, 'desktop.db'),
      onHelperEvent: () => undefined,
      onHelperExit: () => undefined,
      onHostStopped: () => undefined,
      onNodeStatus: (view: NodeView): void => {
        statuses.push(view)
      },
      localStatus: () => 'offline',
      ssh: FAKE_SSH,
      nodeTimings: SHORT_TIMINGS
    })
  }

  function readRecordLines({ recordPath }: { readonly recordPath: string }): unknown[] {
    if (!existsSync(recordPath)) return []
    return readFileSync(recordPath, 'utf8')
      .split('\n')
      .filter((line: string): boolean => line !== '')
      .map((line: string): unknown => JSON.parse(line))
  }

  it('WHEN a saved node exists at launch THEN connecting at launch reaches connected, and close stops its ssh child', async () => {
    const recordPath: string = join(directory, 'ssh-record.jsonl')
    vi.stubEnv('FAKE_SSH_RECORD', recordPath)
    saveNodeBeforeLaunch({ sshHost: 'ok.test' })
    const statuses: NodeView[] = []
    const runtime: DesktopRuntime = buildRuntime({ statuses })

    runtime.nodes.connectSavedNodes()

    await vi.waitFor((): void => {
      expect(statuses.at(-1)?.state).toBe('connected')
    }, WAIT_OPTIONS)
    await runtime.close()

    expect(readRecordLines({ recordPath })).toContainEqual({ helperExitCode: 0 })
  })

  it('WHEN stopping a session host fails THEN the remote child still stops, and the error is still reported', async () => {
    const recordPath: string = join(directory, 'ssh-record.jsonl')
    vi.stubEnv('FAKE_SSH_RECORD', recordPath)
    saveNodeBeforeLaunch({ sshHost: 'ok.test' })
    const statuses: NodeView[] = []
    const runtime: DesktopRuntime = buildRuntime({ statuses })
    runtime.nodes.connectSavedNodes()
    await vi.waitFor((): void => {
      expect(statuses.at(-1)?.state).toBe('connected')
    }, WAIT_OPTIONS)
    vi.spyOn(runtime.hosts, 'stopAll').mockRejectedValue(new Error('host did not stop'))

    await expect(runtime.close()).rejects.toThrow('host did not stop')

    expect(readRecordLines({ recordPath })).toContainEqual({ helperExitCode: 0 })
  })
})
