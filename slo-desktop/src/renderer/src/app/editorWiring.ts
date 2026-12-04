import '../styles/editor.css'
import type { NodeId, SidebarSession, WorkspaceBridge } from '../../../shared/contract'
import type { CodeEditorEngine } from '../editor/codeEditorEngine'
import { EditorController } from '../editor/editorController'
import type { OpenInEditorOutcome, OpenInEditorRequest } from '../editor/editorIntent'
import { EditorPanel } from '../editor/editorPanel'
import { MonacoEngine } from '../editor/monaco/monacoEngine'
import { WorkspaceChangeWatcher } from '../editor/workspaceChangeWatcher'

export interface EditorWiringOptions {
  readonly bridge: WorkspaceBridge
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
 * every 5 s while the panel is visible and the window focused (114.a.5).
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
      onOpenFile: ({ path }: { readonly path: string }): void => void this.openFromPanel({ path })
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
   * Runs `/code` (and, from 114.a.6, every "Open in editor" button) and tells the user what happened.
   *
   * @param {{ request: OpenInEditorRequest }} options - The path, line and mode.
   */
  async open({ request }: { readonly request: OpenInEditorRequest }): Promise<void> {
    const outcome: OpenInEditorOutcome = await this.controller.open(request)
    this.showNotice({ message: noticeFor({ outcome, request }) })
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

  private async openFromPanel({ path }: { readonly path: string }): Promise<void> {
    const outcome: OpenInEditorOutcome = await this.controller.openFromPanel({ path })
    if (outcome.kind !== 'opened') this.showNotice({ message: outcome.message })
  }
}

function noticeFor({ outcome, request }: { readonly outcome: OpenInEditorOutcome; readonly request: OpenInEditorRequest }): string {
  if (outcome.kind !== 'opened') return outcome.message
  const at: string = request.line === undefined ? '' : ` at line ${request.line}`
  return `Opened ${request.path}${at} in the editor.`
}
