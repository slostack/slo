import { createHash } from 'node:crypto'
import { DesktopBridgeError, WORKSPACE_OPEN_MAX_BYTES, type ReadOnlyReason, type WorkspaceFile } from '../../shared/contract'
import type { WorkspaceReadChunk } from '../helper/helperContract'

/** Joins the chunks of one file into a WorkspaceFile (114.a.4 §6.4). Pure over an injected `readChunk`. */
export interface WorkspaceFileReader {
  /**
   * Reads the whole file (up to the open limit) as one version-stable text.
   *
   * @throws {DesktopBridgeError} `file_changed` when the file changed during the read twice in a row; any
   * helper error of a chunk request (for example `path_outside_worktree` or `helper_timeout`) as is.
   */
  read(options: { readonly path: string }): Promise<WorkspaceFile>
}

export interface CreateWorkspaceFileReaderOptions {
  /** Asks the helper for one chunk starting at `offsetBytes`. Each call is its own short helper request. */
  readonly readChunk: (input: { readonly path: string; readonly offsetBytes: number }) => Promise<WorkspaceReadChunk>
  /** Bytes after which the reader stops even if the helper sends more. Defaults to the 5 MiB open limit. */
  readonly maxBytes?: number
}

/** One pass over the chunks: either a version-stable file or a sign that the file changed underneath. */
type ReadAttempt = { readonly kind: 'stable'; readonly file: WorkspaceFile } | { readonly kind: 'changed' }

const FILE_CHANGED_MESSAGE: string = 'The file changed while it was being read. Try again.'

/**
 * Builds the reader main uses for `readWorkspaceFile`.
 *
 * Rules: chunks are requested until one says `isLast`. If two chunks report different versions, or the
 * sha256 of the joined bytes differs from `version.sha256` (a change that kept mtime and size), the read
 * restarts once and then fails with `file_changed`. Text is decoded as strict UTF-8; invalid UTF-8 opens
 * read-only (`not_utf8`) with replacement characters. A cut at the open limit may split a character, so the
 * last partial sequence of a truncated file is dropped rather than reported as invalid.
 *
 * @param {CreateWorkspaceFileReaderOptions} options - The chunk request and the byte cap.
 * @returns {WorkspaceFileReader} The reader.
 */
export function createWorkspaceFileReader({
  readChunk,
  maxBytes = WORKSPACE_OPEN_MAX_BYTES
}: CreateWorkspaceFileReaderOptions): WorkspaceFileReader {
  const readOnce = async ({ path }: { readonly path: string }): Promise<ReadAttempt> => {
    const chunks: WorkspaceReadChunk[] = []
    const parts: Buffer[] = []
    let offsetBytes: number = 0
    for (;;) {
      const chunk: WorkspaceReadChunk = await readChunk({ path, offsetBytes })
      if (chunks.length > 0 && !isSameVersion({ left: chunk, right: chunks[0] })) return { kind: 'changed' }
      const bytes: Buffer = Buffer.from(chunk.chunkBase64, 'base64')
      chunks.push(chunk)
      parts.push(bytes)
      offsetBytes += bytes.length
      if (chunk.isLast || offsetBytes >= maxBytes) break
      // A non-final empty chunk means the file shrank under us.
      if (bytes.length === 0) return { kind: 'changed' }
    }
    const first: WorkspaceReadChunk = chunks[0]
    const joined: Buffer = Buffer.concat(parts)
    if (!first.isBinary && sha256Of(joined) !== first.version.sha256) return { kind: 'changed' }
    return { kind: 'stable', file: buildWorkspaceFile({ first, joined }) }
  }

  return {
    read: async ({ path }: { readonly path: string }): Promise<WorkspaceFile> => {
      for (let attempt: number = 0; attempt < 2; attempt += 1) {
        const result: ReadAttempt = await readOnce({ path })
        if (result.kind === 'stable') return result.file
      }
      throw new DesktopBridgeError({ code: 'file_changed', message: FILE_CHANGED_MESSAGE })
    }
  }
}

function buildWorkspaceFile({ first, joined }: { readonly first: WorkspaceReadChunk; readonly joined: Buffer }): WorkspaceFile {
  const decoded: { readonly text: string; readonly isUtf8: boolean } = decodeText({
    bytes: joined,
    isCut: first.readOnlyReason === 'truncated_at_open_limit'
  })
  const readOnlyReason: ReadOnlyReason | null = first.readOnlyReason ?? (decoded.isUtf8 ? null : 'not_utf8')
  return {
    path: first.path,
    text: decoded.text,
    version: first.version,
    totalBytes: first.totalBytes,
    isEditable: readOnlyReason === null,
    readOnlyReason,
    lineEnding: first.lineEnding
  }
}

/**
 * Decodes UTF-8 strictly. `ignoreBOM` keeps a byte-order mark in the text, so a later save writes it back.
 * With `isCut`, a trailing partial character (the open limit cut it) is left pending and dropped.
 */
function decodeText({ bytes, isCut }: { readonly bytes: Buffer; readonly isCut: boolean }): { readonly text: string; readonly isUtf8: boolean } {
  try {
    return { text: new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes, { stream: isCut }), isUtf8: true }
  } catch {
    return { text: new TextDecoder('utf-8', { fatal: false, ignoreBOM: true }).decode(bytes, { stream: isCut }), isUtf8: false }
  }
}

function isSameVersion({ left, right }: { readonly left: WorkspaceReadChunk; readonly right: WorkspaceReadChunk }): boolean {
  return (
    left.version.mtimeNs === right.version.mtimeNs &&
    left.version.sizeBytes === right.version.sizeBytes &&
    left.version.sha256 === right.version.sha256
  )
}

function sha256Of(bytes: Buffer): string {
  return createHash('sha256').update(bytes).digest('hex')
}
