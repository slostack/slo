import { createHash } from 'node:crypto'
import { describe, expect, it } from 'vitest'
import type { WorkspaceWriteResult } from '../src/main/helper/helperContract'
import { createWorkspaceWriteVerifier, type SessionWriteInput } from '../src/main/workspace/workspaceWriteVerifier'
import { DesktopBridgeError, type FileVersion, type WorkspaceFile } from '../src/shared/contract'

/**
 * 114.a.5 §6.6: a save that timed out may still have happened. The verifier never sends a write twice; after a
 * timeout it reads the file once and reports the save as landed (same bytes) or as a conflict (other bytes).
 * The helper is a recording stub passed in through `sendWrite`/`readFile`, because the decision is what is proven
 * here; the real helper journey is `slo/tests/desktop/test_desktop_helper_workspace_journey.py`.
 */

const LOADED: FileVersion = { mtimeNs: '1764840000000000000', sizeBytes: 4, sha256: 'a'.repeat(64) }
const SAVED_TEXT: string = 'const é = 1\n'

function versionOf({ text, mtimeNs }: { readonly text: string; readonly mtimeNs: string }): FileVersion {
  const bytes: Buffer = Buffer.from(text, 'utf8')
  return { mtimeNs, sizeBytes: bytes.length, sha256: createHash('sha256').update(bytes).digest('hex') }
}

function fileWith({ text }: { readonly text: string }): WorkspaceFile {
  return {
    path: 'src/a.ts',
    text,
    version: versionOf({ text, mtimeNs: '1764840000999999999' }),
    totalBytes: Buffer.byteLength(text),
    isEditable: true,
    readOnlyReason: null,
    lineEnding: 'lf'
  }
}

class RecordingWorkspace {
  readonly writes: SessionWriteInput[] = []
  readonly reads: string[] = []

  constructor(private readonly options: { readonly writeOutcome: 'ok' | 'timeout' | 'refused'; readonly diskText: string }) {}

  sendWrite = async (input: SessionWriteInput): Promise<WorkspaceWriteResult> => {
    this.writes.push(input)
    if (this.options.writeOutcome === 'timeout') throw new DesktopBridgeError({ code: 'helper_timeout', message: 'The Slo helper did not answer in time.' })
    if (this.options.writeOutcome === 'refused') throw new DesktopBridgeError({ code: 'path_outside_worktree', message: 'Outside.' })
    return { path: 'src/a.ts', version: versionOf({ text: SAVED_TEXT, mtimeNs: '1764840000555555555' }) }
  }

  readFile = async ({ path }: { readonly path: string }): Promise<WorkspaceFile> => {
    this.reads.push(path)
    return fileWith({ text: this.options.diskText })
  }
}

async function saveThrough({ workspace }: { readonly workspace: RecordingWorkspace }): Promise<FileVersion> {
  const verifier = createWorkspaceWriteVerifier({ sendWrite: workspace.sendWrite, readFile: workspace.readFile })
  return verifier.write({ path: 'src/a.ts', text: SAVED_TEXT, precondition: 'version_matches', expectedVersion: LOADED })
}

describe('WorkspaceWriteVerifier (114.a.5 §6.6)', () => {
  it('sends the UTF-8 bytes once and returns the helper version', async () => {
    const workspace = new RecordingWorkspace({ writeOutcome: 'ok', diskText: '' })

    const version: FileVersion = await saveThrough({ workspace })

    expect(version).toEqual(versionOf({ text: SAVED_TEXT, mtimeNs: '1764840000555555555' }))
    expect(workspace.writes).toEqual([
      { path: 'src/a.ts', contentBase64: Buffer.from(SAVED_TEXT, 'utf8').toString('base64'), precondition: 'version_matches', expectedVersion: LOADED }
    ])
    expect(workspace.reads).toEqual([])
  })

  it('after a timeout, reports the save as landed when the file holds the bytes it sent', async () => {
    const workspace = new RecordingWorkspace({ writeOutcome: 'timeout', diskText: SAVED_TEXT })

    const version: FileVersion = await saveThrough({ workspace })

    expect(version).toEqual(fileWith({ text: SAVED_TEXT }).version)
    expect(workspace.writes).toHaveLength(1)
    expect(workspace.reads).toEqual(['src/a.ts'])
  })

  it('after a timeout, reports file_changed when the file holds other bytes, and never resends', async () => {
    const workspace = new RecordingWorkspace({ writeOutcome: 'timeout', diskText: 'const agent = 2\n' })

    await expect(saveThrough({ workspace })).rejects.toMatchObject({ code: 'file_changed' })
    expect(workspace.writes).toHaveLength(1)
    expect(workspace.reads).toHaveLength(1)
  })

  it('passes any other refusal through without reading', async () => {
    const workspace = new RecordingWorkspace({ writeOutcome: 'refused', diskText: '' })

    await expect(saveThrough({ workspace })).rejects.toMatchObject({ code: 'path_outside_worktree' })
    expect(workspace.reads).toEqual([])
  })
})
