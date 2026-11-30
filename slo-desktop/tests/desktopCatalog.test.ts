import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { CatalogDatabase } from '../src/main/catalog/catalogDatabase'
import { DesktopCatalog, type SessionSource } from '../src/main/catalog/desktopCatalog'
import {
  DesktopBridgeError,
  SIDEBAR_WIDTH_DEFAULT_PX,
  type LocalSessionSummary,
  type SessionAvailability
} from '../src/shared/contract'

const NOW: Date = new Date('2026-11-28T12:00:00.000Z')

const LIVE_NEWER_ID = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f10'
const LIVE_OLDER_ID = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f11'
const HEADLESS_ID = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f12'
const STOPPED_RECENT_ID = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f13'
const STOPPED_OLDER_ID = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f14'

interface TestSessionSource extends SessionSource {
  setSessions(sessions: LocalSessionSummary[]): void
}

function createTestSessionSource(initialSessions: LocalSessionSummary[]): TestSessionSource {
  let sessions: LocalSessionSummary[] = initialSessions
  return {
    setSessions: (nextSessions: LocalSessionSummary[]): void => {
      sessions = nextSessions
    },
    listSessions: async (): Promise<LocalSessionSummary[]> => sessions
  }
}

function buildSession(input: {
  sessionId: string
  availability: SessionAvailability
  updatedAt: string
}): LocalSessionSummary {
  return {
    sessionId: input.sessionId,
    label: `Session ${input.sessionId.slice(-2)}`,
    topicName: null,
    shortId: input.sessionId.slice(0, 8),
    projectPath: '/work/project',
    projectName: 'project',
    updatedAt: input.updatedAt,
    availability: input.availability,
    activity: input.availability === 'stopped' ? 'idle' : 'working',
    ownerKind: input.availability === 'live' ? 'tui' : null,
    parentSessionId: null,
    sessionRole: 'primary'
  }
}

async function expectBridgeError(input: {
  action: Promise<unknown>
  code: string
}): Promise<void> {
  await expect(input.action).rejects.toBeInstanceOf(DesktopBridgeError)
  await expect(input.action).rejects.toMatchObject({ code: input.code })
}

describe('DesktopCatalog', () => {
  let directory: string
  let database: CatalogDatabase
  let sessionSource: TestSessionSource
  let catalog: DesktopCatalog

  beforeEach(() => {
    directory = mkdtempSync(join(tmpdir(), 'desktop-catalog-'))
    database = CatalogDatabase.open({ filePath: join(directory, 'desktop.db') })
    sessionSource = createTestSessionSource([])
    catalog = new DesktopCatalog({ database, sessionSource, clock: () => NOW })
  })

  afterEach(() => {
    database.close()
    rmSync(directory, { recursive: true, force: true })
  })

  describe('hiding a stopped session (A5)', () => {
    it('removes a stopped session from the sidebar list once it is hidden', async () => {
      const stoppedSession: LocalSessionSummary = buildSession({
        sessionId: STOPPED_RECENT_ID,
        availability: 'stopped',
        updatedAt: '2026-11-28T10:30:00.000Z'
      })
      sessionSource.setSessions([stoppedSession])
      await catalog.listSidebarSessions()

      await catalog.hideSession({ sessionId: STOPPED_RECENT_ID })

      expect(await catalog.listSidebarSessions()).toEqual([])
    })

    it('lists the session again and deletes its hidden row when Slo reports it live', async () => {
      const stoppedSession: LocalSessionSummary = buildSession({
        sessionId: STOPPED_RECENT_ID,
        availability: 'stopped',
        updatedAt: '2026-11-28T10:30:00.000Z'
      })
      sessionSource.setSessions([stoppedSession])
      await catalog.listSidebarSessions()
      await catalog.hideSession({ sessionId: STOPPED_RECENT_ID })

      sessionSource.setSessions([{ ...stoppedSession, availability: 'live', activity: 'working', ownerKind: 'tui' }])
      const sidebarSessions = await catalog.listSidebarSessions()

      expect(sidebarSessions.map((session) => session.sessionId)).toEqual([STOPPED_RECENT_ID])
      expect(sidebarSessions[0]).toMatchObject({ availability: 'live', hidden: false })
      expect(database.listHiddenSessionIds().has(STOPPED_RECENT_ID)).toBe(false)
    })
  })

  describe('hiding a running session is refused (A6)', () => {
    it('throws session_is_running and writes no hidden row when the session is live', async () => {
      sessionSource.setSessions([
        buildSession({ sessionId: LIVE_NEWER_ID, availability: 'live', updatedAt: '2026-11-28T11:00:00.000Z' })
      ])
      await catalog.listSidebarSessions()

      await expectBridgeError({
        action: catalog.hideSession({ sessionId: LIVE_NEWER_ID }),
        code: 'session_is_running'
      })
      expect(database.listHiddenSessionIds().size).toBe(0)
    })

    it('throws session_is_running and writes no hidden row when the session is headless', async () => {
      sessionSource.setSessions([
        buildSession({ sessionId: HEADLESS_ID, availability: 'headless', updatedAt: '2026-11-28T11:00:00.000Z' })
      ])
      await catalog.listSidebarSessions()

      await expectBridgeError({
        action: catalog.hideSession({ sessionId: HEADLESS_ID }),
        code: 'session_is_running'
      })
      expect(database.listHiddenSessionIds().size).toBe(0)
    })

    it('throws session_not_found when the session is not in the latest list', async () => {
      sessionSource.setSessions([])
      await catalog.listSidebarSessions()

      await expectBridgeError({
        action: catalog.hideSession({ sessionId: STOPPED_RECENT_ID }),
        code: 'session_not_found'
      })
      expect(database.listHiddenSessionIds().size).toBe(0)
    })
  })

  describe('sidebar order and host flags', () => {
    it('orders live, then headless, then stopped, each newest first by updatedAt', async () => {
      sessionSource.setSessions([
        buildSession({ sessionId: STOPPED_OLDER_ID, availability: 'stopped', updatedAt: '2026-11-28T08:00:00.000Z' }),
        buildSession({ sessionId: LIVE_OLDER_ID, availability: 'live', updatedAt: '2026-11-28T09:00:00.000Z' }),
        buildSession({ sessionId: HEADLESS_ID, availability: 'headless', updatedAt: '2026-11-28T11:00:00.000Z' }),
        buildSession({ sessionId: STOPPED_RECENT_ID, availability: 'stopped', updatedAt: '2026-11-28T10:30:00.000Z' }),
        buildSession({ sessionId: LIVE_NEWER_ID, availability: 'live', updatedAt: '2026-11-28T09:45:00.000Z' })
      ])

      const sidebarSessions = await catalog.listSidebarSessions()

      expect(sidebarSessions.map((session) => session.sessionId)).toEqual([
        LIVE_NEWER_ID,
        LIVE_OLDER_ID,
        HEADLESS_ID,
        STOPPED_RECENT_ID,
        STOPPED_OLDER_ID
      ])
    })

    it('marks only the sessions this desktop hosts as hostedByThisDesktop', async () => {
      sessionSource.setSessions([
        buildSession({ sessionId: LIVE_NEWER_ID, availability: 'live', updatedAt: '2026-11-28T11:00:00.000Z' }),
        buildSession({ sessionId: LIVE_OLDER_ID, availability: 'live', updatedAt: '2026-11-28T09:00:00.000Z' })
      ])
      const hostingCatalog: DesktopCatalog = new DesktopCatalog({
        database,
        sessionSource,
        clock: () => NOW,
        hostedSessionIds: () => new Set([LIVE_NEWER_ID])
      })

      const sidebarSessions = await hostingCatalog.listSidebarSessions()

      expect(sidebarSessions.map((session) => [session.sessionId, session.hostedByThisDesktop])).toEqual([
        [LIVE_NEWER_ID, true],
        [LIVE_OLDER_ID, false]
      ])
    })

    it('tags every sidebar row with the local node id', async () => {
      sessionSource.setSessions([
        buildSession({ sessionId: LIVE_NEWER_ID, availability: 'live', updatedAt: '2026-11-28T11:00:00.000Z' }),
        buildSession({ sessionId: STOPPED_RECENT_ID, availability: 'stopped', updatedAt: '2026-11-28T10:30:00.000Z' })
      ])

      const sidebarSessions = await catalog.listSidebarSessions()

      expect(sidebarSessions.map((session) => session.nodeId)).toEqual(['local', 'local'])
    })
  })

  describe('selection clearing when the selected session is hidden', () => {
    it('clears the saved selection when the selected stopped session is hidden', async () => {
      sessionSource.setSessions([
        buildSession({ sessionId: STOPPED_RECENT_ID, availability: 'stopped', updatedAt: '2026-11-28T10:30:00.000Z' })
      ])
      await catalog.listSidebarSessions()
      catalog.savePreferences({ selectedSessionId: STOPPED_RECENT_ID })

      await catalog.hideSession({ sessionId: STOPPED_RECENT_ID })

      expect(catalog.getPreferences().selectedSessionId).toBeNull()
    })

    it('keeps the saved selection when a different stopped session is hidden', async () => {
      sessionSource.setSessions([
        buildSession({ sessionId: STOPPED_RECENT_ID, availability: 'stopped', updatedAt: '2026-11-28T10:30:00.000Z' }),
        buildSession({ sessionId: STOPPED_OLDER_ID, availability: 'stopped', updatedAt: '2026-11-28T08:00:00.000Z' })
      ])
      await catalog.listSidebarSessions()
      catalog.savePreferences({ selectedSessionId: STOPPED_RECENT_ID })

      await catalog.hideSession({ sessionId: STOPPED_OLDER_ID })

      expect(catalog.getPreferences().selectedSessionId).toBe(STOPPED_RECENT_ID)
    })
  })

  describe('hidden sessions view', () => {
    it('lists only the hidden stopped sessions, newest first', async () => {
      sessionSource.setSessions([
        buildSession({ sessionId: STOPPED_OLDER_ID, availability: 'stopped', updatedAt: '2026-11-28T08:00:00.000Z' }),
        buildSession({ sessionId: STOPPED_RECENT_ID, availability: 'stopped', updatedAt: '2026-11-28T10:30:00.000Z' }),
        buildSession({ sessionId: LIVE_NEWER_ID, availability: 'live', updatedAt: '2026-11-28T11:00:00.000Z' })
      ])
      await catalog.listSidebarSessions()
      await catalog.hideSession({ sessionId: STOPPED_OLDER_ID })
      await catalog.hideSession({ sessionId: STOPPED_RECENT_ID })

      const hiddenSessions: LocalSessionSummary[] = await catalog.listHiddenSessions()

      expect(hiddenSessions.map((session) => session.sessionId)).toEqual([STOPPED_RECENT_ID, STOPPED_OLDER_ID])
    })

    it('lists a restored session in the sidebar again', async () => {
      sessionSource.setSessions([
        buildSession({ sessionId: STOPPED_RECENT_ID, availability: 'stopped', updatedAt: '2026-11-28T10:30:00.000Z' })
      ])
      await catalog.listSidebarSessions()
      await catalog.hideSession({ sessionId: STOPPED_RECENT_ID })

      catalog.unhideSession({ sessionId: STOPPED_RECENT_ID })

      expect((await catalog.listSidebarSessions()).map((session) => session.sessionId)).toEqual([STOPPED_RECENT_ID])
      expect(await catalog.listHiddenSessions()).toEqual([])
    })
  })

  describe('savePreferences', () => {
    it('writes only the provided keys and returns the resulting preferences', () => {
      catalog.savePreferences({ selectedSessionId: STOPPED_RECENT_ID })

      const preferences = catalog.savePreferences({ sidebarWidthPx: 360 })

      expect(preferences).toEqual({ selectedSessionId: STOPPED_RECENT_ID, sidebarWidthPx: 360 })
    })

    it('deletes the saved selection when null is saved', () => {
      catalog.savePreferences({ selectedSessionId: STOPPED_RECENT_ID })

      const preferences = catalog.savePreferences({ selectedSessionId: null })

      expect(preferences.selectedSessionId).toBeNull()
    })

    it('rejects a selection that is not a canonical UUID and writes nothing from the same update', () => {
      expect(() => catalog.savePreferences({ selectedSessionId: 'not-a-uuid', sidebarWidthPx: 360 })).toThrow(
        DesktopBridgeError
      )
      expect(catalog.getPreferences()).toEqual({ selectedSessionId: null, sidebarWidthPx: SIDEBAR_WIDTH_DEFAULT_PX })
    })

    it('rejects a sidebar width that is not a number', () => {
      expect(() => catalog.savePreferences({ sidebarWidthPx: Number.NaN })).toThrow(DesktopBridgeError)
      expect(catalog.getPreferences().sidebarWidthPx).toBe(SIDEBAR_WIDTH_DEFAULT_PX)
    })

    it('rounds a fractional sidebar width to a whole pixel', () => {
      expect(catalog.savePreferences({ sidebarWidthPx: 300.4 }).sidebarWidthPx).toBe(300)
      expect(catalog.savePreferences({ sidebarWidthPx: 300.6 }).sidebarWidthPx).toBe(301)
    })
  })

  describe('getPreferences', () => {
    it('returns the defaults when nothing has been saved', () => {
      expect(catalog.getPreferences()).toEqual({ selectedSessionId: null, sidebarWidthPx: SIDEBAR_WIDTH_DEFAULT_PX })
    })

    it('ignores a stored selection that is not a canonical UUID', () => {
      database.savePreference({ key: 'selected_session_id', value: 'corrupted-value', updatedAt: NOW })

      expect(catalog.getPreferences().selectedSessionId).toBeNull()
    })

    it('ignores a stored sidebar width that is not an integer and returns the default', () => {
      database.savePreference({ key: 'sidebar_width_px', value: 'wide', updatedAt: NOW })

      expect(catalog.getPreferences().sidebarWidthPx).toBe(SIDEBAR_WIDTH_DEFAULT_PX)
    })
  })
})
