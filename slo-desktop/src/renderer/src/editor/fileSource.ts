import type {
  WorkspaceDirectoryListing,
  WorkspaceFile,
  WorkspaceFileIndex,
  WorkspaceStatItem
} from '../../../shared/contract'

/**
 * Where an editor's files come from (114 §6.9). The worktree is one implementation (`WorkspaceClient`); the
 * settings tab will supply another for user skills, so the editor state depends on this port, not on the bridge.
 * 114.a.5 adds `write`.
 */
export interface FileSource {
  read(options: { readonly path: string }): Promise<WorkspaceFile>
  stat(options: { readonly paths: readonly string[] }): Promise<readonly WorkspaceStatItem[]>
}

/** Browsing a source's folders: the explorer and quick open. */
export interface FileListing {
  /** One folder; '' is the root. */
  listDirectory(options: { readonly directory: string }): Promise<WorkspaceDirectoryListing>
  /** The quick-open index. */
  listFiles(): Promise<WorkspaceFileIndex>
}
