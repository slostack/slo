import type {
  FileVersion,
  NodeId,
  SettingsBridge,
  SloInstructionDocument,
  SloInstructionPath,
  WorkspaceDirectoryListing,
  WorkspaceFile,
  WorkspaceFileIndex,
  WorkspaceStatItem,
  WritePrecondition
} from '../../../shared/contract'
import { SloInstructionPathSchema } from '../../../shared/contract'
import type { NodeFolderSource } from './nodeFileEditor'

/**
 * One node's instruction files (`~/.slo/SLO.md`, `~/.slo/ALWAYS_FOLLOW.md`) as an editor file source (114.b.S2). The
 * helper confines every request to those two files and checks every save against the version it replaces. The
 * folder holds nothing else the editor may see, so its listing is the files that exist, at the root.
 */
export class SloInstructionSource implements NodeFolderSource {
  private readonly bridge: SettingsBridge
  private readonly nodeId: NodeId

  constructor({ bridge, nodeId }: { readonly bridge: SettingsBridge; readonly nodeId: NodeId }) {
    this.bridge = bridge
    this.nodeId = nodeId
  }

  read({ path }: { readonly path: string }): Promise<WorkspaceFile> {
    return this.bridge.readSloInstructionFile({ nodeId: this.nodeId, path: instructionPathOf({ path }) })
  }

  stat({ paths }: { readonly paths: readonly string[] }): Promise<readonly WorkspaceStatItem[]> {
    return this.bridge.statSloInstructionPaths({ nodeId: this.nodeId, paths: paths.map((path: string) => instructionPathOf({ path })) })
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
    return this.bridge.writeSloInstructionFile({ nodeId: this.nodeId, path: instructionPathOf({ path }), text, precondition, expectedVersion })
  }

  async listDirectory({ directory }: { readonly directory: string }): Promise<WorkspaceDirectoryListing> {
    const paths: readonly SloInstructionPath[] = directory === '' ? await this.existingPaths() : []
    return {
      directory,
      entries: paths.map((path: SloInstructionPath) => ({ name: path, path, kind: 'file' as const, sizeBytes: null, isSymlink: false })),
      truncated: false
    }
  }

  async listFiles(): Promise<WorkspaceFileIndex> {
    return { paths: [...(await this.existingPaths())], truncated: false }
  }

  private async existingPaths(): Promise<readonly SloInstructionPath[]> {
    const { documents } = await this.bridge.listSloInstructions({ nodeId: this.nodeId })
    return documents.filter((document: SloInstructionDocument) => document.exists).map((document: SloInstructionDocument) => document.path)
  }
}

/** The editor holds paths as text; only the two instruction files are ever opened here, so any other path is a bug. */
function instructionPathOf({ path }: { readonly path: string }): SloInstructionPath {
  return SloInstructionPathSchema.parse(path)
}
