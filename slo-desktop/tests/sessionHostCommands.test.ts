import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { CatalogDatabase } from '../src/main/catalog/catalogDatabase'
import { DesktopCatalog, type SessionSource } from '../src/main/catalog/desktopCatalog'
import { resumeStoppedSession, stopHostedSession } from '../src/main/sessionHost/sessionHostCommands'
import { SessionHostSupervisor } from '../src/main/sessionHost/sessionHostSupervisor'
import { DesktopBridgeError, type LocalSessionSummary, type SessionAvailability } from '../src/shared/contract'

/** 113.a.2.4 §6.5: a resume is refused for a headless or unlisted session, and a stop only reaches a hosted one. */

const HEADLESS_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f71'
const STOPPED_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f72'
const UNLISTED_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f73'

function listedSession(sessionId: string, availability: SessionAvailability): LocalSessionSummary {
  return {
    sessionId,
    label: 'Listed session',
    topicName: null,
    shortId: sessionId.slice(0, 8),
    projectPath: '/work/project',
    projectName: 'project',
    updatedAt: '2026-11-28T10:00:00Z',
    availability,
    activity: 'idle',
    ownerKind: null,
    parentSessionId: null,
    sessionRole: 'primary'
  }
}

describe('session host commands', () => {
  let directory: string
  let database: CatalogDatabase
  let catalog: DesktopCatalog
  let supervisor: SessionHostSupervisor

  beforeEach(async () => {
    directory = mkdtempSync(join(tmpdir(), 'session-host-commands-'))
    database = CatalogDatabase.open({ filePath: join(directory, 'desktop.db') })
    const sessionSource: SessionSource = {
      listSessions: async (): Promise<LocalSessionSummary[]> => [
        listedSession(HEADLESS_ID, 'headless'),
        listedSession(STOPPED_ID, 'stopped')
      ]
    }
    catalog = new DesktopCatalog({ database, sessionSource, clock: () => new Date('2026-11-28T12:00:00Z') })
    await catalog.listSidebarSessions()
    // Never started: the refusals below must not spawn a host.
    supervisor = new SessionHostSupervisor({ command: { executable: '/nonexistent/slo', args: [] }, onHostStopped: () => undefined })
  })

  afterEach(() => {
    database.close()
    rmSync(directory, { recursive: true, force: true })
  })

  it('refuses to resume a headless session with session_is_running', async () => {
    await expect(resumeStoppedSession({ sessionId: HEADLESS_ID, catalog, supervisor })).rejects.toMatchObject({
      code: 'session_is_running'
    })
  })

  it('refuses to resume a session the latest list does not have with session_not_found', async () => {
    const reason: unknown = await resumeStoppedSession({ sessionId: UNLISTED_ID, catalog, supervisor }).catch(
      (error: unknown): unknown => error
    )

    expect(reason).toBeInstanceOf(DesktopBridgeError)
    expect(reason).toMatchObject({ code: 'session_not_found' })
  })

  it('refuses to stop a session this desktop does not host with session_not_found', async () => {
    await expect(stopHostedSession({ sessionId: STOPPED_ID, supervisor })).rejects.toMatchObject({ code: 'session_not_found' })
  })
})
