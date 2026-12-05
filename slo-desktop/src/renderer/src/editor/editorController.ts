import type { NodeId, SidebarSession, WorkspaceBridge } from '../../../shared/contract'
import type { CaretReport, CodeEditorEngine } from './codeEditorEngine'
import type { EditorOpenMode, OpenInEditorOutcome, OpenInEditorRequest } from './editorIntent'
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
  /** Whether a node answers now; a worktree on a disconnected node keeps its text but does not save (114 §6.10). */
  readonly isNodeConnected?: (input: { readonly nodeId: NodeId }) => boolean
}

const NO_SESSION_MESSAGE: string = 'Select a session to open files from its worktree.'

/**
 * The one implementation of `OpenInEditor` (114 §2.5, §6.5.1).
 *
 * WHAT: Keeps one {@link EditorWorkspace} per worktree (`nodeId:projectPath`), starts the engine on first use,
 * opens the request in the viewed session's workspace (a file, or with 114.a.6 its HEAD diff), and shows the panel only
 * when something opened. Routes the engine's edit and ⌘S events to the workspace that holds the document (114.a.5).
 * WHO: `EditorWiring` holds one for the window; `/code`, the chat's Open buttons and file links (114.a.6), and the
 * panel's explorer and quick open call it.
 * WHEN: For the window's lifetime.
 */
export class EditorController {
  private readonly options: EditorControllerOptions
  private readonly workspaces: Map<string, EditorWorkspace> = new Map()
  private shownWorkspace: EditorWorkspace | null = null
  private isEngineStarted: boolean = false
  private readonly unsubscribeEngine: readonly (() => void)[]

  constructor(options: EditorControllerOptions) {
    this.options = options
    this.unsubscribeEngine = [
      options.engine.onDidChangeContent(({ documentId }: { readonly documentId: string }): void => this.workspaceHolding({ documentId })?.contentChanged({ documentId })),
      options.engine.onSaveRequested(({ documentId }: { readonly documentId: string }): void => void this.workspaceHolding({ documentId })?.save({ documentId })),
      // 114.b.E: the status bar follows the caret; an engine without caret reports leaves it blank.
      options.engine.onDidMoveCaret?.((caret: CaretReport): void => options.panel.showCaret({ caret })) ?? ((): void => undefined)
    ]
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

  /**
   * Opens a file chosen in the panel, in the worktree the panel shows: the file (explorer, quick open) or, 114.b.E,
   * its diff against HEAD (the Changes list).
   */
  async openFromPanel({ path, mode = 'file' }: { readonly path: string; readonly mode?: EditorOpenMode }): Promise<OpenInEditorOutcome> {
    if (this.shownWorkspace === null) return { kind: 'refused', code: 'session_not_found', message: NO_SESSION_MESSAGE }
    return this.openInWorkspace({ workspace: this.shownWorkspace, request: { path, mode } })
  }

  // 114.b.E
  /** Reads the git status of the worktree the panel shows again (the agent changed files there). Never rejects. */
  async refreshShownGitStatus(): Promise<void> {
    await this.shownWorkspace?.refreshGitStatus()
  }

  // 114.a.6
  /** Whether the panel shows the worktree a session runs in (an agent change there is worth a disk check at once). */
  showsWorktreeOf({ session }: { readonly session: SidebarSession }): boolean {
    return this.shownWorkspace !== null && this.shownWorkspace.key === worktreeKeyOf({ session })
  }

  /**
   * The disk text of a file of the viewed session's worktree, for an edit row's context.
   *
   * @throws {Error} Without a viewed session, or when the read fails (the caller treats both as "not available").
   */
  async readFileText({ path }: { readonly path: string }): Promise<string> {
    const session: SidebarSession | null = this.options.viewedSession()
    if (session === null) throw new Error(NO_SESSION_MESSAGE)
    return this.workspaceOf({ session }).readDiskText({ path })
  }

  // 114.a.5
  /** One disk check of the worktree the panel shows (the change watcher's poll). Never rejects. */
  async checkShownWorkspace(): Promise<void> {
    await this.shownWorkspace?.checkDisk()
  }

  /** A node connected or disconnected: the banner's disconnected note and the Save buttons follow. */
  nodeConnectivityChanged(): void {
    this.options.panel.render()
  }

  dispose(): void {
    for (const unsubscribe of this.unsubscribeEngine) unsubscribe()
  }

  private workspaceHolding({ documentId }: { readonly documentId: string }): EditorWorkspace | undefined {
    return [...this.workspaces.values()].find((workspace: EditorWorkspace) => workspace.hasDocument({ documentId }))
  }

  private async openInWorkspace({
    workspace,
    request
  }: {
    readonly workspace: EditorWorkspace
    readonly request: OpenInEditorRequest
  }): Promise<OpenInEditorOutcome> {
    await this.startEngineOnce()
    const outcome: OpenInEditorOutcome =
      request.mode === 'diff' ? await workspace.showDiffAgainstHead({ path: request.path }) : await workspace.open({ path: request.path, line: request.line })
    const isFolder: boolean = outcome.kind === 'refused' && outcome.code === 'not_a_file'
    if (outcome.kind !== 'opened' && !isFolder) return outcome
    this.show({ workspace })
    if (isFolder) await this.options.panel.revealDirectory({ path: request.path })
    return isFolder ? { kind: 'opened' } : outcome
  }

  /** Shows a worktree in the panel. 114.b.E: a worktree that was not in view reads its git status once. */
  private show({ workspace }: { readonly workspace: EditorWorkspace }): void {
    const isComingIntoView: boolean = this.shownWorkspace !== workspace || !this.options.panel.isOpen()
    this.shownWorkspace = workspace
    this.options.panel.showWorkspace({ workspace })
    this.options.panel.open()
    if (isComingIntoView) void workspace.refreshGitStatus()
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
    const key: string = worktreeKeyOf({ session })
    const known: EditorWorkspace | undefined = this.workspaces.get(key)
    if (known !== undefined) return known
    const client: WorkspaceClient = new WorkspaceClient({ bridge: this.options.bridge, sessionId: session.sessionId, nodeId: session.nodeId })
    const { nodeId } = session
    const workspace: EditorWorkspace = new EditorWorkspace({
      key,
      files: client,
      listing: client,
      history: client,
      gitStatus: client,
      worktreePath: session.projectPath,
      engine: this.options.engine,
      nodeLabel: this.options.nodeLabelOf({ nodeId }),
      isConnected: (): boolean => this.options.isNodeConnected?.({ nodeId }) ?? true,
      // The panel draws only the workspace it shows, so a change in another one redraws nothing visible.
      onDocumentsChanged: (): void => this.options.panel.render()
    })
    this.workspaces.set(key, workspace)
    return workspace
  }
}

/** A worktree's key: the node and the session's project path (D9). */
function worktreeKeyOf({ session }: { readonly session: SidebarSession }): string {
  return `${session.nodeId}:${session.projectPath}`
}
