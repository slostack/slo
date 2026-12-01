import { chmodSync, existsSync, renameSync } from 'node:fs'
import { basename } from 'node:path'
import { DatabaseSync, type StatementSync } from 'node:sqlite'

/**
 * Preference keys the `preferences` table accepts. The table enforces the same allowlist with a CHECK constraint.
 */
export type PreferenceKey = 'selected_session_id' | 'sidebar_width_px'

/**
 * One saved remote node: the address the user typed, after validation. Mirrors the `remote_nodes` table
 * (113.a.2.9 §4.4). Holds no password or key contents; `identityFile` is a path.
 */
export interface RemoteNodeRow {
  readonly nodeId: string
  readonly label: string
  readonly sshHost: string
  readonly sshPort: number | null
  readonly sshUser: string | null
  readonly identityFile: string | null
  readonly sloPath: string | null
  /** UTC ISO-8601. */
  readonly createdAt: string
}

interface SchemaStep {
  readonly version: number
  readonly sql: string
}

/**
 * Schema steps in order. Step `n` leaves `PRAGMA user_version` at `n`.
 * Shipped steps are never edited; a schema change adds a new step.
 */
const SCHEMA_STEPS: readonly string[] = [
  `CREATE TABLE hidden_sessions (
     session_id TEXT PRIMARY KEY,
     hidden_at TEXT NOT NULL
   );
   CREATE TABLE preferences (
     key TEXT PRIMARY KEY CHECK (key IN ('selected_session_id', 'sidebar_width_px')),
     value TEXT NOT NULL,
     updated_at TEXT NOT NULL
   );`,
  // Step 2: remote node addresses (113.a.2.9 §4.4). Addresses only: no passwords and no key contents.
  `CREATE TABLE remote_nodes (
     node_id       TEXT PRIMARY KEY,
     label         TEXT NOT NULL CHECK (length(label) BETWEEN 1 AND 64),
     ssh_host      TEXT NOT NULL,
     ssh_port      INTEGER CHECK (ssh_port IS NULL OR ssh_port BETWEEN 1 AND 65535),
     ssh_user      TEXT,
     identity_file TEXT,
     slo_path      TEXT,
     created_at    TEXT NOT NULL
   );
   CREATE UNIQUE INDEX remote_nodes_target
     ON remote_nodes (lower(ssh_host), ifnull(ssh_port, 0), ifnull(ssh_user, ''));`
]

/** SQLite primary result codes for "malformed database image" and "file is not a database". */
const CORRUPT_DATABASE_ERROR_CODES: ReadonlySet<number> = new Set([11, 26])

/**
 * SQLITE_CONSTRAINT_UNIQUE, the extended code for a unique index or unique column. Node reports extended
 * codes, so CHECK (275), PRIMARY KEY (1555) and NOT NULL (1299) violations never match it.
 */
const UNIQUE_CONSTRAINT_ERROR_CODE: number = 2067

const OWNER_ONLY_FILE_MODE = 0o600

/** A database file and its WAL and shared-memory side files, which move together when a file is set aside. */
const DATABASE_FILE_SUFFIXES: readonly string[] = ['', '-wal', '-shm']

interface CatalogStatements {
  readonly listHiddenSessionIds: StatementSync
  readonly insertHiddenSession: StatementSync
  readonly deleteHiddenSession: StatementSync
  readonly selectPreference: StatementSync
  readonly upsertPreference: StatementSync
  readonly deletePreference: StatementSync
  readonly listRemoteNodeRows: StatementSync
  readonly insertRemoteNodeRow: StatementSync
  readonly deleteRemoteNodeRow: StatementSync
  readonly countRemoteNodeRows: StatementSync
}

/**
 * Stores the desktop's own choices: hidden sessions, preferences and remote node addresses, in one SQLite file.
 *
 * Holds no liveness, prompt, transcript or credential data; Slo owns those. Remote node addresses hold
 * key file paths, never key contents. Rules about what may be hidden, saved or added belong to
 * `DesktopCatalog` and `RemoteNodeCatalog`. This class only reads and writes rows.
 */
export class CatalogDatabase {
  private readonly database: DatabaseSync
  private readonly statements: CatalogStatements

  private constructor({ database }: { database: DatabaseSync }) {
    this.database = database
    this.statements = prepareStatements({ database })
  }

  /**
   * Open or create the catalog file, migrate it to the current schema and restrict it to owner-only access.
   *
   * A file SQLite cannot read as a database is renamed to `<filePath>.corrupt-<UTC timestamp>`, together
   * with its WAL side files, and a fresh database is created in its place. Hidden sessions and preferences
   * in the moved file are lost; the sidebar then shows every session.
   *
   * @param {{ filePath: string }} input - Absolute path of the desktop database file.
   * @returns {CatalogDatabase} The open, migrated database.
   * @throws {Error} For any other open failure, and when the file's schema is newer than this build supports.
   * Such files are left in place.
   */
  static open({ filePath }: { filePath: string }): CatalogDatabase {
    try {
      return CatalogDatabase.openMigrated({ filePath })
    } catch (error: unknown) {
      if (!isCorruptDatabaseError({ error })) throw error
      moveCorruptFilesAside({ filePath })
      return CatalogDatabase.openMigrated({ filePath })
    }
  }

  /**
   * Return the ids of every hidden session.
   *
   * @returns {Set<string>} Session ids as stored. Empty when nothing is hidden.
   */
  listHiddenSessionIds(): Set<string> {
    const rows: Record<string, unknown>[] = this.statements.listHiddenSessionIds.all()
    return new Set(rows.map((row: Record<string, unknown>) => readTextColumn({ row, column: 'session_id' })))
  }

  /**
   * Record that a session is hidden. Hiding an already-hidden session keeps its original `hidden_at`.
   *
   * @param {{ sessionId: string; hiddenAt: Date }} input - Session id and the moment it was hidden.
   */
  hideSession({ sessionId, hiddenAt }: { sessionId: string; hiddenAt: Date }): void {
    this.statements.insertHiddenSession.run(sessionId, hiddenAt.toISOString())
  }

  /**
   * Delete the hidden rows for the given sessions in one transaction.
   *
   * Ids that are not hidden are ignored. An empty list writes nothing.
   *
   * @param {{ sessionIds: readonly string[] }} input - Session ids to restore.
   */
  unhideSessions({ sessionIds }: { sessionIds: readonly string[] }): void {
    if (sessionIds.length === 0) return
    runInTransaction({
      database: this.database,
      work: () => {
        sessionIds.forEach((sessionId: string) => this.statements.deleteHiddenSession.run(sessionId))
      }
    })
  }

  /**
   * Read one stored preference.
   *
   * @param {{ key: PreferenceKey }} input - Preference to read.
   * @returns {string | null} The stored text, or `null` when no row exists. Callers validate the text.
   */
  getPreference({ key }: { key: PreferenceKey }): string | null {
    const row: Record<string, unknown> | undefined = this.statements.selectPreference.get(key)
    return row === undefined ? null : readTextColumn({ row, column: 'value' })
  }

  /**
   * Store or delete one preference.
   *
   * @param {{ key: PreferenceKey; value: string | null; updatedAt: Date }} input - `value: null` deletes the row,
   * so the key reads back as absent.
   */
  savePreference({ key, value, updatedAt }: { key: PreferenceKey; value: string | null; updatedAt: Date }): void {
    if (value === null) {
      this.statements.deletePreference.run(key)
      return
    }
    this.statements.upsertPreference.run(key, value, updatedAt.toISOString())
  }

  /**
   * Return every saved remote node, oldest first.
   *
   * @returns {RemoteNodeRow[]} Rows ordered by `created_at`, then `node_id`. Empty when no node is saved.
   */
  listRemoteNodeRows(): RemoteNodeRow[] {
    const rows: Record<string, unknown>[] = this.statements.listRemoteNodeRows.all()
    return rows.map((row: Record<string, unknown>): RemoteNodeRow => readRemoteNodeRow({ row }))
  }

  /**
   * Store one remote node. Does not check the node limit; `RemoteNodeCatalog` owns that rule.
   *
   * @param {RemoteNodeRow} row - The validated node to store.
   * @returns {'inserted' | 'duplicate'} `'duplicate'` when another row has the same target: host (case-insensitive),
   * port (an unset port counts as 0) and user (an unset user counts as ''). Nothing is written in that case.
   * @throws {Error} Any other SQLite failure, such as a CHECK violation. These are not reported as duplicates.
   */
  insertRemoteNodeRow(row: RemoteNodeRow): 'inserted' | 'duplicate' {
    try {
      this.statements.insertRemoteNodeRow.run(
        row.nodeId,
        row.label,
        row.sshHost,
        row.sshPort,
        row.sshUser,
        row.identityFile,
        row.sloPath,
        row.createdAt
      )
      return 'inserted'
    } catch (error: unknown) {
      if (!isUniqueConstraintError({ error })) throw error
      return 'duplicate'
    }
  }

  /**
   * Delete the remote node with the given id.
   *
   * @param {{ nodeId: string }} input - Id of the node to delete.
   * @returns {boolean} `true` when a row was deleted, `false` when no row has that id.
   */
  deleteRemoteNodeRow({ nodeId }: { nodeId: string }): boolean {
    return this.statements.deleteRemoteNodeRow.run(nodeId).changes > 0
  }

  /**
   * Count the saved remote nodes.
   *
   * @returns {number} The number of rows in `remote_nodes`, from 0 up.
   */
  countRemoteNodeRows(): number {
    const count: unknown = this.statements.countRemoteNodeRows.get()?.remote_node_count
    if (typeof count !== 'number') throw new Error('Desktop catalog remote node count could not be read.')
    return count
  }

  /**
   * Close the database file. Calling it again is a no-op, so shutdown paths need not track state.
   * The instance must not be used afterwards.
   */
  close(): void {
    if (this.database.isOpen) this.database.close()
  }

  private static openMigrated({ filePath }: { filePath: string }): CatalogDatabase {
    const database: DatabaseSync = new DatabaseSync(filePath)
    try {
      // Before the first write: SQLite creates the WAL and shared-memory files with this file's mode.
      chmodSync(filePath, OWNER_ONLY_FILE_MODE)
      database.exec('PRAGMA journal_mode=WAL')
      migrateSchema({ database })
      return new CatalogDatabase({ database })
    } catch (error: unknown) {
      database.close()
      throw error
    }
  }
}

function prepareStatements({ database }: { database: DatabaseSync }): CatalogStatements {
  return {
    listHiddenSessionIds: database.prepare('SELECT session_id FROM hidden_sessions'),
    insertHiddenSession: database.prepare(
      'INSERT INTO hidden_sessions (session_id, hidden_at) VALUES (?, ?) ON CONFLICT (session_id) DO NOTHING'
    ),
    deleteHiddenSession: database.prepare('DELETE FROM hidden_sessions WHERE session_id = ?'),
    selectPreference: database.prepare('SELECT value FROM preferences WHERE key = ?'),
    upsertPreference: database.prepare(
      `INSERT INTO preferences (key, value, updated_at) VALUES (?, ?, ?)
       ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at`
    ),
    deletePreference: database.prepare('DELETE FROM preferences WHERE key = ?'),
    listRemoteNodeRows: database.prepare(
      `SELECT node_id, label, ssh_host, ssh_port, ssh_user, identity_file, slo_path, created_at
       FROM remote_nodes ORDER BY created_at, node_id`
    ),
    insertRemoteNodeRow: database.prepare(
      `INSERT INTO remote_nodes (node_id, label, ssh_host, ssh_port, ssh_user, identity_file, slo_path, created_at)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?)`
    ),
    deleteRemoteNodeRow: database.prepare('DELETE FROM remote_nodes WHERE node_id = ?'),
    countRemoteNodeRows: database.prepare('SELECT COUNT(*) AS remote_node_count FROM remote_nodes')
  }
}

function migrateSchema({ database }: { database: DatabaseSync }): void {
  const storedVersion: number = readSchemaVersion({ database })
  if (storedVersion > SCHEMA_STEPS.length) {
    throw new Error(
      `Desktop catalog schema version ${storedVersion} is newer than supported version ${SCHEMA_STEPS.length}.`
    )
  }
  pendingSchemaSteps({ storedVersion }).forEach((step: SchemaStep) => applySchemaStep({ database, step }))
}

function pendingSchemaSteps({ storedVersion }: { storedVersion: number }): SchemaStep[] {
  return SCHEMA_STEPS.map((sql: string, index: number): SchemaStep => ({ version: index + 1, sql })).filter(
    (step: SchemaStep) => step.version > storedVersion
  )
}

function applySchemaStep({ database, step }: { database: DatabaseSync; step: SchemaStep }): void {
  runInTransaction({
    database,
    work: () => {
      database.exec(step.sql)
      // A pragma cannot take a bound parameter. The version is an integer from SCHEMA_STEPS, not user input.
      database.exec(`PRAGMA user_version = ${step.version}`)
    }
  })
}

function readSchemaVersion({ database }: { database: DatabaseSync }): number {
  const version: unknown = database.prepare('PRAGMA user_version').get()?.user_version
  if (typeof version !== 'number') throw new Error('Desktop catalog schema version could not be read.')
  return version
}

function runInTransaction({ database, work }: { database: DatabaseSync; work: () => void }): void {
  database.exec('BEGIN IMMEDIATE')
  try {
    work()
    database.exec('COMMIT')
  } catch (error: unknown) {
    database.exec('ROLLBACK')
    throw error
  }
}

function readTextColumn({ row, column }: { row: Record<string, unknown>; column: string }): string {
  const value: unknown = row[column]
  if (typeof value !== 'string') throw new Error(`Desktop catalog column ${column} is not text.`)
  return value
}

function readNullableTextColumn({ row, column }: { row: Record<string, unknown>; column: string }): string | null {
  if (row[column] === null) return null
  return readTextColumn({ row, column })
}

function readNullableIntegerColumn({ row, column }: { row: Record<string, unknown>; column: string }): number | null {
  const value: unknown = row[column]
  if (value === null) return null
  if (typeof value !== 'number') throw new Error(`Desktop catalog column ${column} is not an integer.`)
  return value
}

function readRemoteNodeRow({ row }: { row: Record<string, unknown> }): RemoteNodeRow {
  return {
    nodeId: readTextColumn({ row, column: 'node_id' }),
    label: readTextColumn({ row, column: 'label' }),
    sshHost: readTextColumn({ row, column: 'ssh_host' }),
    sshPort: readNullableIntegerColumn({ row, column: 'ssh_port' }),
    sshUser: readNullableTextColumn({ row, column: 'ssh_user' }),
    identityFile: readNullableTextColumn({ row, column: 'identity_file' }),
    sloPath: readNullableTextColumn({ row, column: 'slo_path' }),
    createdAt: readTextColumn({ row, column: 'created_at' })
  }
}

/** The SQLite extended result code on a thrown error from `node:sqlite`, or `null` when there is none. */
function readSqliteErrorCode({ error }: { error: unknown }): number | null {
  if (typeof error !== 'object' || error === null || !('errcode' in error)) return null
  return typeof error.errcode === 'number' ? error.errcode : null
}

function isCorruptDatabaseError({ error }: { error: unknown }): boolean {
  const errorCode: number | null = readSqliteErrorCode({ error })
  return errorCode !== null && CORRUPT_DATABASE_ERROR_CODES.has(errorCode)
}

function isUniqueConstraintError({ error }: { error: unknown }): boolean {
  return readSqliteErrorCode({ error }) === UNIQUE_CONSTRAINT_ERROR_CODE
}

function moveCorruptFilesAside({ filePath }: { filePath: string }): void {
  // ISO time with ':' and '.' replaced, so the name is valid on every filesystem.
  const timestamp: string = new Date().toISOString().replace(/[:.]/g, '-')
  DATABASE_FILE_SUFFIXES.forEach((suffix: string) => {
    const sourcePath: string = `${filePath}${suffix}`
    if (existsSync(sourcePath)) renameSync(sourcePath, `${sourcePath}.corrupt-${timestamp}`)
  })
  console.warn(
    `Desktop catalog database was unreadable and was moved aside as ${basename(filePath)}.corrupt-${timestamp}. ` +
      'Hidden sessions and preferences were reset.'
  )
}
