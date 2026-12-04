import type {
  FileVersion,
  WorkspaceDirectoryListing,
  WorkspaceFile,
  WorkspaceFileIndex,
  WorkspaceGitStatus,
  WorkspaceHeadText,
  WorkspaceStatItem,
  WritePrecondition
} from '../../../shared/contract'

/**
 * Where an editor's files come from (114 §6.9). The worktree is one implementation (`WorkspaceClient`); the
 * settings tab will supply another for user skills, so the editor state depends on this port, not on the bridge.
 */
export interface FileSource {
  read(options: { readonly path: string }): Promise<WorkspaceFile>
  stat(options: { readonly paths: readonly string[] }): Promise<readonly WorkspaceStatItem[]>
  /** 114.a.5: saves the whole text if the precondition holds and returns the new version; `file_changed` otherwise. */
  write(options: {
    readonly path: string
    readonly text: string
    readonly precondition: WritePrecondition
    readonly expectedVersion?: FileVersion
  }): Promise<FileVersion>
}

/** Browsing a source's folders: the explorer and quick open. */
export interface FileListing {
  /** One folder; '' is the root. */
  listDirectory(options: { readonly directory: string }): Promise<WorkspaceDirectoryListing>
  /** The quick-open index. */
  listFiles(): Promise<WorkspaceFileIndex>
}

// 114.a.6
/** The committed versions of a source's files: the left side of "Open diff in editor". The worktree has one; a source without version control has none. */
export interface HeadTextSource {
  /** The file as HEAD has it. The path may be deleted on disk. */
  readHeadText(options: { readonly path: string }): Promise<WorkspaceHeadText>
}

// 114.b.E
/** How a source's files differ from its last commit: the editor's branch, explorer markers and Changes list. */
export interface WorkingTreeStatusSource {
  /** The branch and the changed files. A source without git answers `isRepository: false`; a failure rejects. */
  readGitStatus(): Promise<WorkspaceGitStatus>
}
