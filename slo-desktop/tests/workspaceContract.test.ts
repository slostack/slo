import { describe, expect, it } from 'vitest'
import {
  DesktopErrorCodeSchema,
  FileVersionSchema,
  IpcChannel,
  StatWorkspacePathsInputSchema,
  WORKSPACE_PATH_MAX_CHARS,
  WorkspaceDirectoryInputSchema,
  WorkspaceFileSchema,
  WorkspacePathInputSchema,
  WORKSPACE_EDIT_MAX_BYTES,
  WriteWorkspaceFileInputSchema,
  WorkspaceGitStatusSchema,
  WorkspaceHeadTextSchema
} from '../src/shared/contract'

/** 114.a.4 §6.2: main checks the shape of every workspace input; the helper confines the path itself. */
const SESSION_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f61'
const SHA256: string = 'a'.repeat(64)

describe('workspace bridge inputs (114.a.4)', () => {
  it('accepts a relative path on the local node and an absolute one on a remote node', () => {
    expect(WorkspacePathInputSchema.safeParse({ sessionId: SESSION_ID, path: 'src/app.ts' }).success).toBe(true)
    expect(
      WorkspacePathInputSchema.safeParse({
        sessionId: SESSION_ID,
        nodeId: '0b7e6c52-9f1a-4d4e-8c2b-3a5f6e7d8c90',
        path: '/work/slo/src/app.ts'
      }).success
    ).toBe(true)
  })

  it('refuses an empty path, a NUL or newline, and a path over 4,096 characters', () => {
    for (const path of ['', 'a\u0000b', 'a\nb', 'a'.repeat(WORKSPACE_PATH_MAX_CHARS + 1)]) {
      expect(WorkspacePathInputSchema.safeParse({ sessionId: SESSION_ID, path }).success).toBe(false)
    }
  })

  it('refuses a node id that is neither local nor a uuid', () => {
    expect(WorkspacePathInputSchema.safeParse({ sessionId: SESSION_ID, nodeId: 'devbox', path: 'a' }).success).toBe(false)
  })

  it('accepts the root folder as an empty directory', () => {
    expect(WorkspaceDirectoryInputSchema.safeParse({ sessionId: SESSION_ID, directory: '' }).success).toBe(true)
  })

  it('asks a stat about 1 to 32 paths', () => {
    expect(StatWorkspacePathsInputSchema.safeParse({ sessionId: SESSION_ID, paths: [] }).success).toBe(false)
    expect(StatWorkspacePathsInputSchema.safeParse({ sessionId: SESSION_ID, paths: Array(33).fill('a') }).success).toBe(false)
    expect(StatWorkspacePathsInputSchema.safeParse({ sessionId: SESSION_ID, paths: ['a'] }).success).toBe(true)
  })
})

describe('workspace results (114.a.4)', () => {
  it('keeps nanosecond times as decimal text, because they exceed 2^53', () => {
    expect(FileVersionSchema.safeParse({ mtimeNs: '1764840000123456789', sizeBytes: 3, sha256: SHA256 }).success).toBe(true)
    expect(FileVersionSchema.safeParse({ mtimeNs: 1764840000123456789, sizeBytes: 3, sha256: SHA256 }).success).toBe(false)
  })

  it('describes a read-only file with its reason', () => {
    const parsed = WorkspaceFileSchema.safeParse({
      path: 'logo.png',
      text: '',
      version: { mtimeNs: '1', sizeBytes: 10, sha256: SHA256 },
      totalBytes: 10,
      isEditable: false,
      readOnlyReason: 'binary',
      lineEnding: 'none'
    })

    expect(parsed.success).toBe(true)
  })

  it('names the workspace error codes and the four read channels', () => {
    for (const code of ['path_invalid', 'path_outside_worktree', 'file_not_found', 'not_a_file', 'workspace_unavailable', 'workspace_unsupported']) {
      expect(DesktopErrorCodeSchema.safeParse(code).success).toBe(true)
    }
    expect(IpcChannel.readWorkspaceFile).toBe('slo:workspace:read-file')
    expect(IpcChannel.listWorkspaceDirectory).toBe('slo:workspace:list')
    expect(IpcChannel.listWorkspaceFiles).toBe('slo:workspace:list-files')
    expect(IpcChannel.statWorkspacePaths).toBe('slo:workspace:stat')
  })
})

describe('workspace write input (114.a.5)', () => {
  const VERSION = { mtimeNs: '1764840000123456789', sizeBytes: 3, sha256: SHA256 }

  it('accepts a version_matches write naming its version and a must_not_exist write without one', () => {
    expect(
      WriteWorkspaceFileInputSchema.safeParse({ sessionId: SESSION_ID, path: 'a.ts', text: 'x', precondition: 'version_matches', expectedVersion: VERSION }).success
    ).toBe(true)
    expect(WriteWorkspaceFileInputSchema.safeParse({ sessionId: SESSION_ID, path: 'a.ts', text: 'x', precondition: 'must_not_exist' }).success).toBe(true)
  })

  it('refuses version_matches without expectedVersion, and any blind overwrite (D13)', () => {
    expect(WriteWorkspaceFileInputSchema.safeParse({ sessionId: SESSION_ID, path: 'a.ts', text: 'x', precondition: 'version_matches' }).success).toBe(false)
    expect(WriteWorkspaceFileInputSchema.safeParse({ sessionId: SESSION_ID, path: 'a.ts', text: 'x', precondition: 'overwrite' }).success).toBe(false)
  })

  it('counts the edit limit in UTF-8 bytes, not characters', () => {
    const atLimit: string = 'é'.repeat(WORKSPACE_EDIT_MAX_BYTES / 2)
    const overLimit: string = `${atLimit}a`

    expect(WriteWorkspaceFileInputSchema.safeParse({ sessionId: SESSION_ID, path: 'a.ts', text: atLimit, precondition: 'must_not_exist' }).success).toBe(true)
    expect(WriteWorkspaceFileInputSchema.safeParse({ sessionId: SESSION_ID, path: 'a.ts', text: overLimit, precondition: 'must_not_exist' }).success).toBe(false)
  })

  it('names the write error codes and channel', () => {
    for (const code of ['file_changed', 'file_too_large', 'file_read_only']) expect(DesktopErrorCodeSchema.safeParse(code).success).toBe(true)
    expect(IpcChannel.writeWorkspaceFile).toBe('slo:workspace:write-file')
  })
})

describe('workspace HEAD text (114.a.6)', () => {
  it('names its channel and accepts text, a missing file and a repository-less worktree', () => {
    expect(IpcChannel.readWorkspaceHeadText).toBe('slo:workspace:head-text')
    expect(WorkspaceHeadTextSchema.safeParse({ path: 'a.ts', existsInHead: true, text: 'x\n', isBinary: false, reason: null }).success).toBe(true)
    expect(WorkspaceHeadTextSchema.safeParse({ path: 'a.ts', existsInHead: false, text: null, isBinary: false, reason: 'not_a_repository' }).success).toBe(true)
    expect(WorkspaceHeadTextSchema.safeParse({ path: 'a.ts', existsInHead: false, text: null, isBinary: false, reason: 'unknown' }).success).toBe(false)
  })
})

describe('workspace git status (114.b.E)', () => {
  it('names its channel and accepts a repository, a detached HEAD and a folder without git', () => {
    expect(IpcChannel.readWorkspaceGitStatus).toBe('slo:workspace:git-status')
    expect(WorkspaceGitStatusSchema.safeParse({ isRepository: true, branch: 'main', changes: [{ path: 'a.ts', change: 'untracked' }], truncated: false }).success).toBe(true)
    expect(WorkspaceGitStatusSchema.safeParse({ isRepository: true, branch: null, changes: [], truncated: true }).success).toBe(true)
    expect(WorkspaceGitStatusSchema.safeParse({ isRepository: false, branch: null, changes: [], truncated: false }).success).toBe(true)
    expect(WorkspaceGitStatusSchema.safeParse({ isRepository: true, branch: 'main', changes: [{ path: 'a.ts', change: 'copied' }], truncated: false }).success).toBe(false)
  })
})

