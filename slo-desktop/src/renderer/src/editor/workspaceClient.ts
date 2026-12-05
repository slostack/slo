import type {
  FileVersion,
  NodeId,
  WorkspaceBridge,
  WorkspaceDirectoryListing,
  WorkspaceFile,
  WorkspaceFileIndex,
  WorkspaceGitStatus,
  WorkspaceHeadText,
  WorkspaceStatItem,
  WritePrecondition
} from '../../../shared/contract'
import type { FileListing, FileSource, HeadTextSource, WorkingTreeStatusSource } from './fileSource'

/**
 * The worktree as a file source: every request names the session that confines it and the node it runs on.
 *
 * The session is fixed at creation (`accessSessionId`, 114 §6.5.1), so switching chat tabs never changes which
 * session confines an already open file.
 */
export class WorkspaceClient implements FileSource, FileListing, HeadTextSource, WorkingTreeStatusSource {
  private readonly bridge: WorkspaceBridge
  private readonly sessionId: string
  private readonly nodeId: NodeId

  constructor({ bridge, sessionId, nodeId }: { readonly bridge: WorkspaceBridge; readonly sessionId: string; readonly nodeId: NodeId }) {
    this.bridge = bridge
    this.sessionId = sessionId
    this.nodeId = nodeId
  }

  read({ path }: { readonly path: string }): Promise<WorkspaceFile> {
    return this.bridge.readWorkspaceFile({ sessionId: this.sessionId, nodeId: this.nodeId, path })
  }

  stat({ paths }: { readonly paths: readonly string[] }): Promise<readonly WorkspaceStatItem[]> {
    return this.bridge.statWorkspacePaths({ sessionId: this.sessionId, nodeId: this.nodeId, paths: [...paths] })
  }

  // 114.a.5
  write({
    path,
    text,
    precondition,
    expectedVersion
  }: {
    readonly path: string
    readonly text: string
    readonly precondition: WritePrecondition
    readonly expectedVersion?: FileVersion
  }): Promise<FileVersion> {
    return this.bridge.writeWorkspaceFile({ sessionId: this.sessionId, nodeId: this.nodeId, path, text, precondition, expectedVersion })
  }

  listDirectory({ directory }: { readonly directory: string }): Promise<WorkspaceDirectoryListing> {
    return this.bridge.listWorkspaceDirectory({ sessionId: this.sessionId, nodeId: this.nodeId, directory })
  }

  listFiles(): Promise<WorkspaceFileIndex> {
    return this.bridge.listWorkspaceFiles({ sessionId: this.sessionId, nodeId: this.nodeId })
  }

  // 114.a.6
  readHeadText({ path }: { readonly path: string }): Promise<WorkspaceHeadText> {
    return this.bridge.readWorkspaceHeadText({ sessionId: this.sessionId, nodeId: this.nodeId, path })
  }

  // 114.b.E
  readGitStatus(): Promise<WorkspaceGitStatus> {
    return this.bridge.readWorkspaceGitStatus({ sessionId: this.sessionId, nodeId: this.nodeId })
  }
}
