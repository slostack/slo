import { createHash } from 'node:crypto'
import { DesktopBridgeError, type FileVersion, type WorkspaceFile, type WritePrecondition } from '../../shared/contract'
import type { WorkspaceWriteInput, WorkspaceWriteResult } from '../helper/helperContract'

/** One save as main receives it: the whole text and the precondition the helper must check. */
export interface VerifiedWriteRequest {
  readonly path: string
  readonly text: string
  readonly precondition: WritePrecondition
  readonly expectedVersion?: FileVersion
}

/**
 * Sends one save and makes its outcome certain (114.a.5 §6.6).
 *
 * `helper_timeout` does not mean the helper did not write: main's 10 s timer can fire while the helper is still
 * replacing the file. So a timed-out save is never sent again. The verifier reads the file once (queued behind
 * the write on the serial helper) and compares its hash with the bytes it sent.
 */
export interface WorkspaceWriteVerifier {
  /**
   * Saves the text and returns the file's new version.
   *
   * @throws {DesktopBridgeError} `file_changed` when the precondition failed, or when a save that timed out did
   * not leave the sent bytes on disk; any other helper error (for example `file_too_large`) as is.
   */
  write(request: VerifiedWriteRequest): Promise<FileVersion>
}

/** A `workspace_write` without its session: the caller binds the session and the node. */
export type SessionWriteInput = Omit<WorkspaceWriteInput, 'sessionId'>

export interface CreateWorkspaceWriteVerifierOptions {
  /** Sends one `workspace_write`. The verifier calls it exactly once per save. */
  readonly sendWrite: (input: SessionWriteInput) => Promise<WorkspaceWriteResult>
  /** Reads the whole file, as `readWorkspaceFile` does. Used only after a timeout. */
  readonly readFile: (input: { readonly path: string }) => Promise<WorkspaceFile>
}

const UNCERTAIN_SAVE_MESSAGE: string = 'The save did not answer in time, and the file on disk is not your text.'

/**
 * Builds the verifier main uses for `writeWorkspaceFile`. Pure over the injected helper calls.
 *
 * @param {CreateWorkspaceWriteVerifierOptions} options - The write request and the whole-file read of one node.
 * @returns {WorkspaceWriteVerifier} The verifier.
 */
export function createWorkspaceWriteVerifier({ sendWrite, readFile }: CreateWorkspaceWriteVerifierOptions): WorkspaceWriteVerifier {
  return {
    write: async ({ path, text, precondition, expectedVersion }: VerifiedWriteRequest): Promise<FileVersion> => {
      const bytes: Buffer = Buffer.from(text, 'utf8')
      const sentSha256: string = createHash('sha256').update(bytes).digest('hex')
      try {
        const written: WorkspaceWriteResult = await sendWrite({ path, contentBase64: bytes.toString('base64'), precondition, expectedVersion })
        return written.version
      } catch (error: unknown) {
        if (!(error instanceof DesktopBridgeError) || error.code !== 'helper_timeout') throw error
        return versionIfLanded({ path, sentSha256, readFile })
      }
    }
  }
}

/** After a timeout: the file's version when it holds the sent bytes, else `file_changed`. A failed read is also a conflict. */
async function versionIfLanded({
  path,
  sentSha256,
  readFile
}: {
  readonly path: string
  readonly sentSha256: string
  readonly readFile: (input: { readonly path: string }) => Promise<WorkspaceFile>
}): Promise<FileVersion> {
  const onDisk: WorkspaceFile | null = await readFile({ path }).catch((): null => null)
  if (onDisk !== null && onDisk.version.sha256 === sentSha256) return onDisk.version
  throw new DesktopBridgeError({ code: 'file_changed', message: UNCERTAIN_SAVE_MESSAGE })
}
