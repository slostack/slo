import '../styles/editor.css'
import type { NodeId, SidebarSession, SloDesktopBridge, WorkspaceBridge } from '../../../shared/contract'
import type { ChatEditor } from '../chat/actions/editorActions'
import type { CodeEditorEngine } from '../editor/codeEditorEngine'
import { EditorController } from '../editor/editorController'
import type { EditorOpenMode, OpenInEditorOutcome, OpenInEditorRequest } from '../editor/editorIntent'
import { EditorPanel } from '../editor/editorPanel'
import type { EditorWorkspace } from '../editor/editorWorkspace'
import { MonacoEngine } from '../editor/monaco/monacoEngine'
import { WorkspaceChangeWatcher } from '../editor/workspaceChangeWatcher'

export interface EditorWiringOptions {
  /** The workspace calls, plus the clipboard for the header's Copy path button (113.a.2.7 §6). */
  readonly bridge: WorkspaceBridge & Pick<SloDesktopBridge, 'copyText'>
  readonly viewedSession: () => SidebarSession | null
  readonly nodeLabelOf: (input: { readonly nodeId: NodeId }) => string
  /** Whether a node answers now (114.a.5): saves on a disconnected node wait for it. */
  readonly isNodeConnected: (input: { readonly nodeId: NodeId }) => boolean
  /** Shows a short message to the user (the app's toast). */
  readonly showNotice: (input: { readonly message: string }) => void
}

/**
 * The editor's one hook into the app (114 §8.3): `DesktopApp` builds this, mounts {@link element} right of the
 * chat, and calls {@link open} for `/code`. Everything else about the editor stays behind it, so the app file
 * (owned by 114.a.3) changes by a few lines only.
 *
 * Files are drawn by Monaco, which loads the first time the editor opens. Open files are checked against the disk
 * every 5 s while the panel is visible and the window focused (114.a.5), and at once when the agent changes a file of
 * the shown worktree (114.a.6). {@link chatEditor} is what the chat's Open buttons and file links call (114.a.6).
 */
export class EditorWiring {
  private readonly panel: EditorPanel
  private readonly engine: CodeEditorEngine = new MonacoEngine()
  private readonly controller: EditorController
  private readonly watcher: WorkspaceChangeWatcher
  private readonly showNotice: (input: { readonly message: string }) => void

  constructor({ bridge, viewedSession, nodeLabelOf, isNodeConnected, showNotice }: EditorWiringOptions) {
    this.showNotice = showNotice
    this.panel = new EditorPanel({
      onOpenFile: ({ path }: { readonly path: string }): void => void this.openFromPanel({ path }),
      onCompare: ({ workspace, documentId }: { readonly workspace: EditorWorkspace; readonly documentId: string }): void =>
        void workspace.resolveConflict({ documentId, choice: 'compare' }),
      onWordWrapChanged: ({ isOn }: { readonly isOn: boolean }): void => this.engine.setWordWrap({ isOn }),
      // 114.b.E: a row of the Changes list shows that file's diff against HEAD.
      onOpenDiff: ({ path }: { readonly path: string }): void => void this.openFromPanel({ path, mode: 'diff' }),
      copyText: (input: { readonly text: string }): Promise<void> => bridge.copyText(input)
    })
    this.controller = new EditorController({ bridge, panel: this.panel, engine: this.engine, viewedSession, nodeLabelOf, isNodeConnected })
    this.watcher = new WorkspaceChangeWatcher({
      isPanelVisible: (): boolean => this.panel.isOpen(),
      checkDisk: (): Promise<void> => this.controller.checkShownWorkspace()
    })
    this.watcher.start()
  }

  /** The panel, hidden until a file opens. */
  get element(): HTMLElement {
    return this.panel.element
  }

  /**
   * Runs `/code` and tells the user what happened, success included.
   *
   * @param {{ request: OpenInEditorRequest }} options - The path, line and mode.
   */
  async open({ request }: { readonly request: OpenInEditorRequest }): Promise<void> {
    const outcome: OpenInEditorOutcome = await this.controller.open(request)
    this.showNotice({ message: noticeFor({ outcome, request }) })
  }

  // 114.a.6
  /**
   * The editor as the chat uses it: Open buttons and file links (the chat shows only refusals and notes, a click is
   * its own feedback), and the disk text for an edit row's context. All bound to the viewed session.
   */
  get chatEditor(): ChatEditor {
    return {
      openInEditor: (request: OpenInEditorRequest): Promise<OpenInEditorOutcome> => this.controller.open(request),
      showNotice: this.showNotice,
      readFileText: (input: { readonly path: string }): Promise<string> => this.controller.readFileText(input)
    }
  }

  /**
   * A live `edit` or `write` result of a session changed files (S6-0): when the panel shows that session's worktree,
   * its open files are checked at once instead of at the next poll, and (114.b.E) its git status is read again.
   */
  agentChangedFiles({ session }: { readonly session: SidebarSession }): void {
    if (!this.controller.showsWorktreeOf({ session })) return
    void this.watcher.checkAfterChange()
    void this.controller.refreshShownGitStatus()
  }

  /** A node or the local helper connected or disconnected (114.a.5): redraws the disconnected note and Save. */
  nodeConnectivityChanged(): void {
    this.controller.nodeConnectivityChanged()
  }

  dispose(): void {
    this.watcher.dispose()
    this.controller.dispose()
    this.engine.dispose()
  }

  private async openFromPanel({ path, mode }: { readonly path: string; readonly mode?: EditorOpenMode }): Promise<void> {
    const outcome: OpenInEditorOutcome = await this.controller.openFromPanel({ path, mode })
    if (outcome.kind !== 'opened') this.showNotice({ message: outcome.message })
  }
}

function noticeFor({ outcome, request }: { readonly outcome: OpenInEditorOutcome; readonly request: OpenInEditorRequest }): string {
  if (outcome.kind !== 'opened') return outcome.message
  if (outcome.note !== undefined) return outcome.note
  const at: string = request.line === undefined ? '' : ` at line ${request.line}`
  return `Opened ${request.path}${at} in the editor.`
}
