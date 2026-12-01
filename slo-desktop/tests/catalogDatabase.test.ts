import { existsSync, mkdtempSync, readdirSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { DatabaseSync } from 'node:sqlite'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { CatalogDatabase, type RemoteNodeRow } from '../src/main/catalog/catalogDatabase'
import { DesktopCatalog, type SessionSource } from '../src/main/catalog/desktopCatalog'
import { SIDEBAR_WIDTH_MAX_PX, SIDEBAR_WIDTH_MIN_PX } from '../src/shared/contract'

const SELECTED_SESSION_ID = '3f1e6c0a-2b7d-4e9a-8c1f-0a1b2c3d4e01'
const UPDATED_AT: Date = new Date('2026-11-28T10:00:00.000Z')
const OWNER_ONLY_MODE = 0o600

const EMPTY_SESSION_SOURCE: SessionSource = { listSessions: async () => [] }

function fileMode({ path }: { path: string }): number {
  return statSync(path).mode & 0o777
}

describe('CatalogDatabase', () => {
  let directory: string
  let filePath: string
  let openDatabases: CatalogDatabase[]

  function openTracked(): CatalogDatabase {
    const database: CatalogDatabase = CatalogDatabase.open({ filePath })
    openDatabases.push(database)
    return database
  }

  beforeEach(() => {
    directory = mkdtempSync(join(tmpdir(), 'desktop-catalog-db-'))
    filePath = join(directory, 'desktop.db')
    openDatabases = []
  })

  afterEach(() => {
    openDatabases.forEach((database: CatalogDatabase) => database.close())
    rmSync(directory, { recursive: true, force: true })
    vi.restoreAllMocks()
  })

  describe('saved selection survives a restart (A4)', () => {
    it('returns the saved selection when the file is reopened after close', () => {
      const first: CatalogDatabase = openTracked()
      first.savePreference({ key: 'selected_session_id', value: SELECTED_SESSION_ID, updatedAt: UPDATED_AT })
      first.close()

      const reopened: CatalogDatabase = openTracked()

      expect(reopened.getPreference({ key: 'selected_session_id' })).toBe(SELECTED_SESSION_ID)
    })

    it('returns the hidden session ids when the file is reopened after close', () => {
      const first: CatalogDatabase = openTracked()
      first.hideSession({ sessionId: SELECTED_SESSION_ID, hiddenAt: UPDATED_AT })
      first.close()

      const reopened: CatalogDatabase = openTracked()

      expect(reopened.listHiddenSessionIds()).toEqual(new Set([SELECTED_SESSION_ID]))
    })

    it('returns null when the saved selection was deleted before reopening', () => {
      const first: CatalogDatabase = openTracked()
      first.savePreference({ key: 'selected_session_id', value: SELECTED_SESSION_ID, updatedAt: UPDATED_AT })
      first.savePreference({ key: 'selected_session_id', value: null, updatedAt: UPDATED_AT })
      first.close()

      const reopened: CatalogDatabase = openTracked()

      expect(reopened.getPreference({ key: 'selected_session_id' })).toBeNull()
    })
  })

  describe('corrupt file recovery (A7)', () => {
    it('moves a file that is not a database aside and opens a fresh database', () => {
      const garbageBytes: string = 'this is not a sqlite database\n'
      writeFileSync(filePath, garbageBytes)
      const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined)

      const database: CatalogDatabase = openTracked()

      const movedFileName: string | undefined = readdirSync(directory).find((name: string) =>
        /^desktop\.db\.corrupt-/.test(name)
      )
      expect(movedFileName).toBeDefined()
      expect(readFileSync(join(directory, movedFileName as string), 'utf8')).toBe(garbageBytes)
      expect(database.listHiddenSessionIds()).toEqual(new Set())
      expect(database.getPreference({ key: 'selected_session_id' })).toBeNull()
      expect(warn).toHaveBeenCalledTimes(1)
    })

    it('stores a sidebar width below the minimum as the minimum width', () => {
      const catalog: DesktopCatalog = new DesktopCatalog({
        database: openTracked(),
        sessionSource: EMPTY_SESSION_SOURCE,
        clock: () => UPDATED_AT
      })

      const preferences = catalog.savePreferences({ sidebarWidthPx: 100 })

      expect(preferences.sidebarWidthPx).toBe(SIDEBAR_WIDTH_MIN_PX)
      expect(catalog.getPreferences().sidebarWidthPx).toBe(SIDEBAR_WIDTH_MIN_PX)
    })

    it('stores a sidebar width above the maximum as the maximum width', () => {
      const catalog: DesktopCatalog = new DesktopCatalog({
        database: openTracked(),
        sessionSource: EMPTY_SESSION_SOURCE,
        clock: () => UPDATED_AT
      })

      const preferences = catalog.savePreferences({ sidebarWidthPx: 900 })

      expect(preferences.sidebarWidthPx).toBe(SIDEBAR_WIDTH_MAX_PX)
      expect(catalog.getPreferences().sidebarWidthPx).toBe(SIDEBAR_WIDTH_MAX_PX)
    })

    it('refuses to open a database written by a newer schema version without moving it aside', () => {
      const newerSchema: DatabaseSync = new DatabaseSync(filePath)
      newerSchema.exec('PRAGMA user_version = 99')
      newerSchema.close()

      expect(() => CatalogDatabase.open({ filePath })).toThrow(/newer than supported/)
      expect(readdirSync(directory).some((name: string) => name.includes('.corrupt-'))).toBe(false)
    })
  })

  describe('remote node storage (113.a.2.9)', () => {
    const REMOTE_NODES_SCHEMA_VERSION = 2
    const NODE_ID: string = '4d2e7f10-8a3b-4c5d-9e6f-7a8b9c0d1e2f'
    const OTHER_NODE_ID: string = '4d2e7f10-8a3b-4c5d-9e6f-7a8b9c0d1e30'
    const LATER_NODE_ID: string = '4d2e7f10-8a3b-4c5d-9e6f-7a8b9c0d1e40'
    const EARLIER_CREATED_AT: string = '2026-11-28T10:00:00.000Z'
    const LATER_CREATED_AT: string = '2026-11-28T11:00:00.000Z'
    /** SQLITE_CONSTRAINT_CHECK. Only SQLITE_CONSTRAINT_UNIQUE (2067) means a duplicate target. */
    const SQLITE_CONSTRAINT_CHECK_ERRCODE = 275

    /** Schema version 1 as shipped before remote nodes. Migration tests start from this file, not from SCHEMA_STEPS. */
    const VERSION_1_SCHEMA_SQL: string = `CREATE TABLE hidden_sessions (
       session_id TEXT PRIMARY KEY,
       hidden_at TEXT NOT NULL
     );
     CREATE TABLE preferences (
       key TEXT PRIMARY KEY CHECK (key IN ('selected_session_id', 'sidebar_width_px')),
       value TEXT NOT NULL,
       updated_at TEXT NOT NULL
     );`

    function buildRemoteNodeRow(overrides: Partial<RemoteNodeRow> = {}): RemoteNodeRow {
      return {
        nodeId: NODE_ID,
        label: 'Devbox',
        sshHost: 'devbox',
        sshPort: null,
        sshUser: null,
        identityFile: null,
        sloPath: null,
        createdAt: EARLIER_CREATED_AT,
        ...overrides
      }
    }

    function readUserVersion({ filePath }: { filePath: string }): number {
      const inspector: DatabaseSync = new DatabaseSync(filePath)
      try {
        return Number(inspector.prepare('PRAGMA user_version').get()?.user_version)
      } finally {
        inspector.close()
      }
    }

    function readSchemaObjectNames({ filePath, type }: { filePath: string; type: 'table' | 'index' }): string[] {
      const inspector: DatabaseSync = new DatabaseSync(filePath)
      try {
        const rows: Record<string, unknown>[] = inspector
          .prepare('SELECT name FROM sqlite_master WHERE type = ?')
          .all(type)
        return rows.map((row: Record<string, unknown>): string => String(row.name))
      } finally {
        inspector.close()
      }
    }

    function createVersion1File({ filePath, sessionId }: { filePath: string; sessionId: string }): void {
      const legacy: DatabaseSync = new DatabaseSync(filePath)
      try {
        legacy.exec('PRAGMA journal_mode=WAL')
        legacy.exec(VERSION_1_SCHEMA_SQL)
        legacy.exec('PRAGMA user_version = 1')
        legacy
          .prepare('INSERT INTO hidden_sessions (session_id, hidden_at) VALUES (?, ?)')
          .run(sessionId, EARLIER_CREATED_AT)
        legacy
          .prepare('INSERT INTO preferences (key, value, updated_at) VALUES (?, ?, ?)')
          .run('selected_session_id', sessionId, EARLIER_CREATED_AT)
      } finally {
        legacy.close()
      }
    }

    function captureError({ action }: { action: () => unknown }): unknown {
      try {
        action()
      } catch (error: unknown) {
        return error
      }
      throw new Error('Expected the action to throw.')
    }

    it('reaches schema version 2 with the remote_nodes table and its unique index when the file is new', () => {
      openTracked()

      expect(readUserVersion({ filePath })).toBe(REMOTE_NODES_SCHEMA_VERSION)
      expect(readSchemaObjectNames({ filePath, type: 'table' })).toContain('remote_nodes')
      expect(readSchemaObjectNames({ filePath, type: 'index' })).toContain('remote_nodes_target')
    })

    it('migrates a version 1 file to version 2 and keeps its hidden session and preference (A5)', () => {
      createVersion1File({ filePath, sessionId: SELECTED_SESSION_ID })

      const migrated: CatalogDatabase = openTracked()

      expect(readUserVersion({ filePath })).toBe(REMOTE_NODES_SCHEMA_VERSION)
      expect(migrated.listHiddenSessionIds()).toEqual(new Set([SELECTED_SESSION_ID]))
      expect(migrated.getPreference({ key: 'selected_session_id' })).toBe(SELECTED_SESSION_ID)
      expect(migrated.listRemoteNodeRows()).toEqual([])
    })

    it('round-trips every optional address field when all of them are set', () => {
      const database: CatalogDatabase = openTracked()
      const remoteNodeRow: RemoteNodeRow = buildRemoteNodeRow({
        sshPort: 2222,
        sshUser: 'dev',
        identityFile: '~/.ssh/id_ed25519',
        sloPath: '~/.local/bin/slo'
      })

      expect(database.insertRemoteNodeRow(remoteNodeRow)).toBe('inserted')
      expect(database.listRemoteNodeRows()).toEqual([remoteNodeRow])
    })

    it('returns null for each unset optional address field when the node is saved without them', () => {
      const database: CatalogDatabase = openTracked()
      const remoteNodeRow: RemoteNodeRow = buildRemoteNodeRow()

      database.insertRemoteNodeRow(remoteNodeRow)

      expect(database.listRemoteNodeRows()).toEqual([
        { ...remoteNodeRow, sshPort: null, sshUser: null, identityFile: null, sloPath: null }
      ])
    })

    it('lists rows by created_at, then by node_id when created_at is equal', () => {
      const database: CatalogDatabase = openTracked()
      database.insertRemoteNodeRow(
        buildRemoteNodeRow({ nodeId: LATER_NODE_ID, sshHost: 'late', createdAt: LATER_CREATED_AT })
      )
      database.insertRemoteNodeRow(buildRemoteNodeRow({ nodeId: OTHER_NODE_ID, sshHost: 'tie-b' }))
      database.insertRemoteNodeRow(buildRemoteNodeRow({ nodeId: NODE_ID, sshHost: 'tie-a' }))

      expect(database.listRemoteNodeRows().map((row: RemoteNodeRow): string => row.nodeId)).toEqual([
        NODE_ID,
        OTHER_NODE_ID,
        LATER_NODE_ID
      ])
    })

    it('returns duplicate when the same target differs only in host letter case', () => {
      const database: CatalogDatabase = openTracked()
      database.insertRemoteNodeRow(buildRemoteNodeRow({ sshHost: 'devbox', sshPort: 22, sshUser: 'dev' }))

      const outcome: 'inserted' | 'duplicate' = database.insertRemoteNodeRow(
        buildRemoteNodeRow({ nodeId: OTHER_NODE_ID, sshHost: 'DevBox', sshPort: 22, sshUser: 'dev' })
      )

      expect(outcome).toBe('duplicate')
      expect(database.countRemoteNodeRows()).toBe(1)
    })

    it('returns duplicate when both rows leave the port unset', () => {
      const database: CatalogDatabase = openTracked()
      database.insertRemoteNodeRow(buildRemoteNodeRow({ sshHost: 'devbox', sshPort: null }))

      const outcome: 'inserted' | 'duplicate' = database.insertRemoteNodeRow(
        buildRemoteNodeRow({ nodeId: OTHER_NODE_ID, sshHost: 'devbox', sshPort: null })
      )

      expect(outcome).toBe('duplicate')
    })

    it('returns inserted when only the port differs, including an unset port against port 22', () => {
      const database: CatalogDatabase = openTracked()
      database.insertRemoteNodeRow(buildRemoteNodeRow({ sshHost: 'devbox', sshPort: null }))

      const outcome: 'inserted' | 'duplicate' = database.insertRemoteNodeRow(
        buildRemoteNodeRow({ nodeId: OTHER_NODE_ID, sshHost: 'devbox', sshPort: 22 })
      )

      expect(outcome).toBe('inserted')
      expect(database.countRemoteNodeRows()).toBe(2)
    })

    it('returns inserted when only the user differs', () => {
      const database: CatalogDatabase = openTracked()
      database.insertRemoteNodeRow(buildRemoteNodeRow({ sshHost: 'devbox', sshUser: 'alice' }))

      const outcome: 'inserted' | 'duplicate' = database.insertRemoteNodeRow(
        buildRemoteNodeRow({ nodeId: OTHER_NODE_ID, sshHost: 'devbox', sshUser: 'bob' })
      )

      expect(outcome).toBe('inserted')
    })

    it('rethrows a CHECK violation instead of reporting a duplicate', () => {
      const database: CatalogDatabase = openTracked()

      const error: unknown = captureError({
        action: () => database.insertRemoteNodeRow(buildRemoteNodeRow({ sshPort: 70_000 }))
      })

      expect(error).toMatchObject({ errcode: SQLITE_CONSTRAINT_CHECK_ERRCODE })
      expect(database.countRemoteNodeRows()).toBe(0)
    })

    it('deletes the row and reports true, then reports false when no row matches', () => {
      const database: CatalogDatabase = openTracked()
      database.insertRemoteNodeRow(buildRemoteNodeRow())

      expect(database.deleteRemoteNodeRow({ nodeId: NODE_ID })).toBe(true)
      expect(database.deleteRemoteNodeRow({ nodeId: NODE_ID })).toBe(false)
      expect(database.listRemoteNodeRows()).toEqual([])
    })

    it('returns the number of stored rows when nodes are saved', () => {
      const database: CatalogDatabase = openTracked()
      expect(database.countRemoteNodeRows()).toBe(0)

      database.insertRemoteNodeRow(buildRemoteNodeRow())
      database.insertRemoteNodeRow(buildRemoteNodeRow({ nodeId: OTHER_NODE_ID, sshHost: 'build-server' }))

      expect(database.countRemoteNodeRows()).toBe(2)
    })
  })

  describe('file permissions', () => {
    it('creates the database file with owner-only permissions', () => {
      openTracked()

      expect(fileMode({ path: filePath })).toBe(OWNER_ONLY_MODE)
    })

    it('keeps the WAL side file owner-only while the database is open', () => {
      const database: CatalogDatabase = openTracked()
      database.hideSession({ sessionId: SELECTED_SESSION_ID, hiddenAt: UPDATED_AT })
      const walPath: string = `${filePath}-wal`

      expect(existsSync(walPath)).toBe(true)
      expect(fileMode({ path: walPath })).toBe(OWNER_ONLY_MODE)
    })
  })
})
