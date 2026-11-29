import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { DatabaseSync } from 'node:sqlite'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { CatalogDatabase, type RemoteNodeRow } from '../src/main/catalog/catalogDatabase'
import { RemoteNodeCatalog } from '../src/main/nodes/remoteNodeCatalog'
import { DesktopBridgeError, MAX_REMOTE_NODES, type AddRemoteNodeInput } from '../src/shared/contract'

const CREATED_AT: Date = new Date('2026-11-28T10:00:00.000Z')

function buildAddRemoteNodeInput(overrides: Partial<AddRemoteNodeInput> = {}): AddRemoteNodeInput {
  return {
    label: 'Devbox',
    sshHost: 'devbox.example.test',
    sshPort: null,
    sshUser: null,
    identityFile: null,
    sloPath: null,
    ...overrides
  }
}

/** Valid UUIDs 1, 2, 3 ... so each test knows the id a new node gets. */
function createSequentialNodeIds(): () => string {
  let counter: number = 0
  return (): string => {
    counter += 1
    return `00000000-0000-4000-8000-${String(counter).padStart(12, '0')}`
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

describe('RemoteNodeCatalog', () => {
  let directory: string
  let filePath: string
  let openDatabases: CatalogDatabase[]

  function openDatabase(): CatalogDatabase {
    const database: CatalogDatabase = CatalogDatabase.open({ filePath })
    openDatabases.push(database)
    return database
  }

  function buildCatalog({
    database,
    newNodeId = createSequentialNodeIds()
  }: {
    database: CatalogDatabase
    newNodeId?: () => string
  }): RemoteNodeCatalog {
    return new RemoteNodeCatalog({ database, clock: () => CREATED_AT, newNodeId })
  }

  beforeEach(() => {
    directory = mkdtempSync(join(tmpdir(), 'slo-nodes-'))
    filePath = join(directory, 'desktop.db')
    openDatabases = []
  })

  afterEach(() => {
    openDatabases.forEach((database: CatalogDatabase) => database.close())
    rmSync(directory, { recursive: true, force: true })
  })

  describe('add', () => {
    it('returns the saved node with a trimmed label, a new id and the clock time when the input is valid', () => {
      const catalog: RemoteNodeCatalog = buildCatalog({ database: openDatabase() })

      const remoteNodeRow: RemoteNodeRow = catalog.add(buildAddRemoteNodeInput({ label: '  Devbox  ' }))

      expect(remoteNodeRow).toEqual({
        nodeId: '00000000-0000-4000-8000-000000000001',
        label: 'Devbox',
        sshHost: 'devbox.example.test',
        sshPort: null,
        sshUser: null,
        identityFile: null,
        sloPath: null,
        createdAt: '2026-11-28T10:00:00.000Z'
      })
    })

    it('keeps the saved node when the file is reopened after close (A1)', () => {
      const first: CatalogDatabase = openDatabase()
      const savedNode: RemoteNodeRow = buildCatalog({ database: first }).add(buildAddRemoteNodeInput())
      first.close()

      const reopenedCatalog: RemoteNodeCatalog = buildCatalog({ database: openDatabase() })

      expect(reopenedCatalog.list()).toEqual([savedNode])
    })

    it('throws invalid_request and saves nothing when sloPath contains a shell character (A2)', () => {
      const catalog: RemoteNodeCatalog = buildCatalog({ database: openDatabase() })

      const error: unknown = captureError({
        action: () => catalog.add(buildAddRemoteNodeInput({ sloPath: 'slo; id' }))
      })

      expect(error).toBeInstanceOf(DesktopBridgeError)
      expect(error).toMatchObject({
        code: 'invalid_request',
        message: 'The request does not match the bridge contract.'
      })
      expect(catalog.list()).toEqual([])
    })

    it('throws invalid_request and saves nothing when sshHost starts with a dash (A2)', () => {
      const catalog: RemoteNodeCatalog = buildCatalog({ database: openDatabase() })

      const error: unknown = captureError({
        action: () => catalog.add(buildAddRemoteNodeInput({ sshHost: '-oProxyCommand=x' }))
      })

      expect(error).toMatchObject({ code: 'invalid_request' })
      expect(catalog.list()).toEqual([])
    })

    it('throws node_already_added and keeps one row when the same target is added again (A3)', () => {
      const catalog: RemoteNodeCatalog = buildCatalog({ database: openDatabase() })
      catalog.add(buildAddRemoteNodeInput({ sshHost: 'devbox.example.test', sshPort: 2222, sshUser: 'dev' }))

      const error: unknown = captureError({
        action: () =>
          catalog.add(
            buildAddRemoteNodeInput({
              label: 'Devbox again',
              sshHost: 'DEVBOX.example.test',
              sshPort: 2222,
              sshUser: 'dev'
            })
          )
      })

      expect(error).toMatchObject({
        code: 'node_already_added',
        message: 'This node is already in the list.'
      })
      expect(catalog.list()).toHaveLength(1)
    })

    it('throws node_limit_reached when 16 nodes are saved and a 17th is added (A3)', () => {
      const catalog: RemoteNodeCatalog = buildCatalog({ database: openDatabase() })
      for (let index: number = 1; index <= MAX_REMOTE_NODES; index += 1) {
        catalog.add(buildAddRemoteNodeInput({ label: `Node ${index}`, sshHost: `host-${index}.example.test` }))
      }

      const error: unknown = captureError({
        action: () => catalog.add(buildAddRemoteNodeInput({ sshHost: 'host-17.example.test' }))
      })

      expect(error).toMatchObject({
        code: 'node_limit_reached',
        message: 'You can add at most 16 remote nodes.'
      })
      expect(catalog.list()).toHaveLength(MAX_REMOTE_NODES)
    })
  })

  describe('list', () => {
    it('lists nodes in the order they were added when created_at is equal', () => {
      const catalog: RemoteNodeCatalog = buildCatalog({ database: openDatabase() })
      catalog.add(buildAddRemoteNodeInput({ label: 'Bravo', sshHost: 'bravo.example.test' }))
      catalog.add(buildAddRemoteNodeInput({ label: 'Alpha', sshHost: 'alpha.example.test' }))

      expect(catalog.list().map((remoteNodeRow): string => remoteNodeRow.label)).toEqual(['Bravo', 'Alpha'])
    })
  })

  describe('remove', () => {
    it('removes the node from the list when it is removed (A4)', () => {
      const catalog: RemoteNodeCatalog = buildCatalog({ database: openDatabase() })
      const savedNode: RemoteNodeRow = catalog.add(buildAddRemoteNodeInput())

      catalog.remove({ nodeId: savedNode.nodeId })

      expect(catalog.list()).toEqual([])
    })

    it('throws node_not_found when no node has the given id', () => {
      const catalog: RemoteNodeCatalog = buildCatalog({ database: openDatabase() })

      const error: unknown = captureError({
        action: () => catalog.remove({ nodeId: '00000000-0000-4000-8000-0000000000ff' })
      })

      expect(error).toMatchObject({ code: 'node_not_found', message: 'This node is not in the list.' })
    })
  })

  describe('storage shape', () => {
    it('stores only the §4.4 address columns when the table is created, with no secret column (§9)', () => {
      const database: CatalogDatabase = openDatabase()
      buildCatalog({ database }).add(buildAddRemoteNodeInput())

      const inspector: DatabaseSync = new DatabaseSync(filePath)
      try {
        const columns: Record<string, unknown>[] = inspector.prepare('PRAGMA table_info(remote_nodes)').all()
        expect(columns.map((column: Record<string, unknown>): unknown => column.name)).toEqual([
          'node_id',
          'label',
          'ssh_host',
          'ssh_port',
          'ssh_user',
          'identity_file',
          'slo_path',
          'created_at'
        ])
      } finally {
        inspector.close()
      }
    })
  })
})
