import type {
  FileVersion,
  NodeId,
  SettingsBridge,
  WorkspaceDirectoryListing,
  WorkspaceFile,
  WorkspaceFileIndex,
  WorkspaceStatItem,
  WritePrecondition
} from '../../../shared/contract'
import type { FileListing, FileSource } from '../editor/fileSource'

/**
 * One node's user skills folder as an editor file source (114 §6.9, 114.b.S): the settings tab's skill editor is the
 * 114 `EditorWorkspace` over this source instead of a worktree. Every request names the node; the helper confines each
 * path to the user skills folder and checks every save against the version it replaces.
 */
export class UserSkillSource implements FileSource, FileListing {
  private readonly bridge: SettingsBridge
  private readonly nodeId: NodeId

  constructor({ bridge, nodeId }: { readonly bridge: SettingsBridge; readonly nodeId: NodeId }) {
    this.bridge = bridge
    this.nodeId = nodeId
  }

  read({ path }: { readonly path: string }): Promise<WorkspaceFile> {
    return this.bridge.readUserSkillFile({ nodeId: this.nodeId, path })
  }

  stat({ paths }: { readonly paths: readonly string[] }): Promise<readonly WorkspaceStatItem[]> {
    return this.bridge.statUserSkillPaths({ nodeId: this.nodeId, paths: [...paths] })
  }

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
    return this.bridge.writeUserSkillFile({ nodeId: this.nodeId, path, text, precondition, expectedVersion })
  }

  listDirectory({ directory }: { readonly directory: string }): Promise<WorkspaceDirectoryListing> {
    return this.bridge.listUserSkillDirectory({ nodeId: this.nodeId, directory })
  }

  listFiles(): Promise<WorkspaceFileIndex> {
    return this.bridge.listUserSkillFiles({ nodeId: this.nodeId })
  }
}
