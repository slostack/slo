import { createHash } from 'node:crypto'
import { describe, expect, it } from 'vitest'
import type { WorkspaceReadChunk } from '../src/main/helper/helperContract'
import { createWorkspaceFileReader } from '../src/main/workspace/workspaceFileReader'
import { DesktopBridgeError, type FileVersion, type ReadOnlyReason } from '../src/shared/contract'

/**
 * 114.a.4 §6.4: main joins a file's chunks into one WorkspaceFile. The helper side is a scripted
 * `readChunk` that serves real bytes the way the helper does (offset, chunk size, version per request).
 */

const CHUNK_BYTES: number = 4

interface DiskState {
  bytes: Buffer
  mtimeNs: string
  /** The hash the helper reports; normally the hash of `bytes`. */
  reportedSha256?: string
  readOnlyReason?: ReadOnlyReason | null
  isBinary?: boolean
}

function sha256Of(bytes: Buffer): string {
  return createHash('sha256').update(bytes).digest('hex')
}

/** Serves chunks of `disk`; `beforeChunk` may change the disk between requests, as an agent edit would. */
function buildChunkServer({ disk, beforeChunk }: { readonly disk: DiskState; readonly beforeChunk?: (request: number) => void }): {
  readonly readChunk: (input: { readonly path: string; readonly offsetBytes: number }) => Promise<WorkspaceReadChunk>
  readonly requestCount: () => number
} {
  let requests: number = 0
  return {
    requestCount: (): number => requests,
    readChunk: async ({ path, offsetBytes }): Promise<WorkspaceReadChunk> => {
      beforeChunk?.(requests)
      requests += 1
      const version: FileVersion = { mtimeNs: disk.mtimeNs, sizeBytes: disk.bytes.length, sha256: disk.reportedSha256 ?? sha256Of(disk.bytes) }
      const chunk: Buffer = disk.isBinary === true ? Buffer.alloc(0) : disk.bytes.subarray(offsetBytes, offsetBytes + CHUNK_BYTES)
      return {
        path,
        version,
        totalBytes: disk.bytes.length,
        offsetBytes,
        chunkBase64: chunk.toString('base64'),
        isLast: disk.isBinary === true || offsetBytes + chunk.length >= disk.bytes.length,
        isBinary: disk.isBinary === true,
        readOnlyReason: disk.readOnlyReason ?? (disk.isBinary === true ? 'binary' : null),
        lineEnding: 'lf'
      }
    }
  }
}

describe('createWorkspaceFileReader (114.a.4 §6.4)', () => {
  it('joins every chunk into the file text with its version', async () => {
    const disk: DiskState = { bytes: Buffer.from('héllo, wörld\n', 'utf8'), mtimeNs: '1764840000123456789' }
    const server = buildChunkServer({ disk })

    const file = await createWorkspaceFileReader({ readChunk: server.readChunk }).read({ path: 'src/a.ts' })

    expect(file.text).toBe('héllo, wörld\n')
    expect(file.version).toEqual({ mtimeNs: '1764840000123456789', sizeBytes: 15, sha256: sha256Of(disk.bytes) })
    expect(file).toMatchObject({ path: 'src/a.ts', isEditable: true, readOnlyReason: null, totalBytes: 15 })
    expect(server.requestCount()).toBe(4)
  })

  it('restarts once when the version changes between chunks, and returns the new content', async () => {
    const disk: DiskState = { bytes: Buffer.from('aaaaaaaaaa'), mtimeNs: '1' }
    const server = buildChunkServer({
      disk,
      beforeChunk: (request: number): void => {
        if (request === 1) Object.assign(disk, { bytes: Buffer.from('bbbbbbbbbb'), mtimeNs: '2' })
      }
    })

    const file = await createWorkspaceFileReader({ readChunk: server.readChunk }).read({ path: 'a.txt' })

    expect(file.text).toBe('bbbbbbbbbb')
    expect(file.version.mtimeNs).toBe('2')
  })

  it('fails with file_changed when the file keeps changing', async () => {
    const disk: DiskState = { bytes: Buffer.from('aaaaaaaaaa'), mtimeNs: '1' }
    const server = buildChunkServer({
      disk,
      beforeChunk: (request: number): void => {
        disk.mtimeNs = String(request)
      }
    })

    const read = createWorkspaceFileReader({ readChunk: server.readChunk }).read({ path: 'a.txt' })

    await expect(read).rejects.toMatchObject({ code: 'file_changed' })
    await expect(read).rejects.toBeInstanceOf(DesktopBridgeError)
  })

  it('restarts when the joined bytes do not match the reported hash although the stamps stayed equal', async () => {
    const disk: DiskState = { bytes: Buffer.from('abcdefgh'), mtimeNs: '1', reportedSha256: sha256Of(Buffer.from('other!!!')) }
    const server = buildChunkServer({
      disk,
      beforeChunk: (request: number): void => {
        if (request === 2) disk.reportedSha256 = undefined
      }
    })

    const file = await createWorkspaceFileReader({ readChunk: server.readChunk }).read({ path: 'a.txt' })

    expect(file.text).toBe('abcdefgh')
    expect(server.requestCount()).toBe(4)
  })

  it('fails with file_changed when the hash never matches', async () => {
    const disk: DiskState = { bytes: Buffer.from('abcdefgh'), mtimeNs: '1', reportedSha256: 'c'.repeat(64) }

    const read = createWorkspaceFileReader({ readChunk: buildChunkServer({ disk }).readChunk }).read({ path: 'a.txt' })

    await expect(read).rejects.toMatchObject({ code: 'file_changed' })
  })

  it('opens invalid UTF-8 read-only with replacement characters', async () => {
    const disk: DiskState = { bytes: Buffer.from([0x61, 0xff, 0x62]), mtimeNs: '1' }

    const file = await createWorkspaceFileReader({ readChunk: buildChunkServer({ disk }).readChunk }).read({ path: 'a.txt' })

    expect(file).toMatchObject({ text: 'a�b', isEditable: false, readOnlyReason: 'not_utf8' })
  })

  it('stops at the open limit and keeps the helper reason when a cut splits a character', async () => {
    const bytes: Buffer = Buffer.from('abcdefgé', 'utf8')
    // The helper hashes only the bytes it sends: the first `maxBytes` of a file over the open limit.
    const disk: DiskState = { bytes, mtimeNs: '1', readOnlyReason: 'truncated_at_open_limit', reportedSha256: sha256Of(bytes.subarray(0, 8)) }
    const server = buildChunkServer({ disk })

    const file = await createWorkspaceFileReader({ readChunk: server.readChunk, maxBytes: 8 }).read({ path: 'a.txt' })

    expect(file.text).toBe('abcdefg')
    expect(file).toMatchObject({ isEditable: false, readOnlyReason: 'truncated_at_open_limit', totalBytes: 9 })
    expect(server.requestCount()).toBe(2)
  })

  it('returns no text for a binary file', async () => {
    const disk: DiskState = { bytes: Buffer.from([0x89, 0x50, 0x00, 0x01]), mtimeNs: '1', isBinary: true }

    const file = await createWorkspaceFileReader({ readChunk: buildChunkServer({ disk }).readChunk }).read({ path: 'logo.png' })

    expect(file).toMatchObject({ text: '', isEditable: false, readOnlyReason: 'binary', totalBytes: 4 })
  })
})
