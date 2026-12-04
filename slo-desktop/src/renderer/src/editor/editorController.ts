import type { NodeId, SidebarSession, WorkspaceBridge } from '../../../shared/contract'
import type { CodeEditorEngine } from './codeEditorEngine'
import type { OpenInEditorOutcome, OpenInEditorRequest } from './editorIntent'
import type { EditorPanel } from './editorPanel'
import { EditorWorkspace } from './editorWorkspace'
import { WorkspaceClient } from './workspaceClient'

export interface EditorControllerOptions {
  readonly bridge: WorkspaceBridge
  readonly panel: EditorPanel
  readonly engine: CodeEditorEngine
  /** The session the user is viewing; its id confines the request and its worktree picks the workspace (D9). */
  readonly viewedSession: () => SidebarSession | null
  /** A node's label for user-visible text. */
  readonly nodeLabelOf: (input: { readonly nodeId: NodeId }) => string
}

const NO_SESSION_MESSAGE: string = 'Select a session to open files from its worktree.'

/**
 * The one implementation of `OpenInEditor` (114 §2.5, §6.5.1).
 *
 * WHAT: Keeps one {@link EditorWorkspace} per worktree (`nodeId:projectPath`), starts the engine on first use,
 * opens the request in the viewed session's workspace, and shows the panel only when something opened.
 * WHO: `EditorWiring` holds one for the window; `/code` and the panel's explorer and quick open call it.
 * WHEN: For the window's lifetime.
 */
export class EditorController {
  private readonly options: EditorControllerOptions
  private readonly workspaces: Map<string, EditorWorkspace> = new Map()
  private shownWorkspace: EditorWorkspace | null = null
  private isEngineStarted: boolean = false

  constructor(options: EditorControllerOptions) {
    this.options = options
  }

  /**
   * Opens a file (or reveals a folder) of the viewed session's worktree.
   *
   * @returns {Promise<OpenInEditorOutcome>} `opened`, or the refusal the user should see. The panel opens only on
   * `opened`; a refused or unsupported request leaves it as it was.
   */
  async open(request: OpenInEditorRequest): Promise<OpenInEditorOutcome> {
    const session: SidebarSession | null = this.options.viewedSession()
    if (session === null) return { kind: 'refused', code: 'session_not_found', message: NO_SESSION_MESSAGE }
    return this.openInWorkspace({ workspace: this.workspaceOf({ session }), request })
  }

  /** Opens a file chosen in the panel, in the worktree the panel shows. */
  async openFromPanel({ path }: { readonly path: string }): Promise<OpenInEditorOutcome> {
    if (this.shownWorkspace === null) return { kind: 'refused', code: 'session_not_found', message: NO_SESSION_MESSAGE }
    return this.openInWorkspace({ workspace: this.shownWorkspace, request: { path, mode: 'file' } })
  }

  private async openInWorkspace({
    workspace,
    request
  }: {
    readonly workspace: EditorWorkspace
    readonly request: OpenInEditorRequest
  }): Promise<OpenInEditorOutcome> {
    await this.startEngineOnce()
    const outcome: OpenInEditorOutcome = await workspace.open({ path: request.path, line: request.line })
    const isFolder: boolean = outcome.kind === 'refused' && outcome.code === 'not_a_file'
    if (outcome.kind !== 'opened' && !isFolder) return outcome
    this.show({ workspace })
    if (isFolder) await this.options.panel.revealDirectory({ path: request.path })
    return { kind: 'opened' }
  }

  private show({ workspace }: { readonly workspace: EditorWorkspace }): void {
    this.shownWorkspace = workspace
    this.options.panel.showWorkspace({ workspace })
    this.options.panel.open()
  }

  private async startEngineOnce(): Promise<void> {
    if (this.isEngineStarted) return
    await this.options.engine.start({ host: this.options.panel.surfaceHost() })
    this.isEngineStarted = true
  }

  /**
   * The workspace of a session's worktree, created on first use with that session as its access session, so
   * later requests from it keep the same confinement even after the user switches tabs (114 §6.5.1).
   */
  private workspaceOf({ session }: { readonly session: SidebarSession }): EditorWorkspace {
    const key: string = `${session.nodeId}:${session.projectPath}`
    const known: EditorWorkspace | undefined = this.workspaces.get(key)
    if (known !== undefined) return known
    const client: WorkspaceClient = new WorkspaceClient({ bridge: this.options.bridge, sessionId: session.sessionId, nodeId: session.nodeId })
    const workspace: EditorWorkspace = new EditorWorkspace({
      key,
      files: client,
      listing: client,
      engine: this.options.engine,
      nodeLabel: this.options.nodeLabelOf({ nodeId: session.nodeId })
    })
    this.workspaces.set(key, workspace)
    return workspace
  }
}
