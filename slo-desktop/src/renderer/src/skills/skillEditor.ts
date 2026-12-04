import '../styles/editor.css'
import type { NodeId, SettingsBridge } from '../../../shared/contract'
import type { CodeEditorEngine } from '../editor/codeEditorEngine'
import type { OpenInEditorOutcome } from '../editor/editorIntent'
import { EditorPanel } from '../editor/editorPanel'
import { EditorWorkspace } from '../editor/editorWorkspace'
import { MonacoEngine } from '../editor/monaco/monacoEngine'
import { WorkspaceChangeWatcher } from '../editor/workspaceChangeWatcher'
import type { SettingsNode } from '../settings/settingsSection'
import { UserSkillSource } from './userSkillSource'

export interface SkillEditorOptions {
  readonly bridge: SettingsBridge
  /** Whether the editor is on screen; the change watcher checks open skills only then. */
  readonly isVisible: () => boolean
  /** Shows a failure the user caused in the panel (a file chosen in the explorer that cannot open). */
  readonly showNotice: (input: { readonly message: string }) => void
}

/**
 * The settings tab's skill editor (114.b.S): the 114 editor — {@link EditorPanel}, {@link EditorWorkspace} and its own
 * Monaco engine — over each node's user skills folder ({@link UserSkillSource}) instead of a worktree. Saves, conflicts,
 * reloads and the change watcher are the editor's own; nothing here forks them.
 *
 * WHO: `UserSkillsSection` holds one for the window.
 * WHEN: Monaco loads the first time a skill opens for editing; the editor lives until the window closes.
 */
export class SkillEditor {
  private readonly bridge: SettingsBridge
  private readonly showNotice: (input: { readonly message: string }) => void
  private readonly panel: EditorPanel
  private readonly engine: CodeEditorEngine = new MonacoEngine()
  private readonly watcher: WorkspaceChangeWatcher
  /** One workspace per node: open skills of a node stay open while another node is shown. */
  private readonly workspaceByNodeId: Map<NodeId, EditorWorkspace> = new Map()
  private shownWorkspace: EditorWorkspace | null = null
  private isEngineStarted: boolean = false
  private readonly unsubscribeEngine: readonly (() => void)[]

  constructor({ bridge, isVisible, showNotice }: SkillEditorOptions) {
    this.bridge = bridge
    this.showNotice = showNotice
    this.panel = new EditorPanel({
      onOpenFile: ({ path }: { readonly path: string }): void => void this.openInShownWorkspace({ path }),
      onCompare: ({ workspace, documentId }: { readonly workspace: EditorWorkspace; readonly documentId: string }): void =>
        void workspace.resolveConflict({ documentId, choice: 'compare' }),
      onWordWrapChanged: ({ isOn }: { readonly isOn: boolean }): void => this.engine.setWordWrap({ isOn })
    })
    this.unsubscribeEngine = [
      this.engine.onDidChangeContent(({ documentId }: { readonly documentId: string }): void => this.workspaceHolding({ documentId })?.contentChanged({ documentId })),
      this.engine.onSaveRequested(({ documentId }: { readonly documentId: string }): void => void this.saveDocument({ documentId }))
    ]
    this.watcher = new WorkspaceChangeWatcher({
      isPanelVisible: (): boolean => isVisible() && this.panel.isOpen(),
      checkDisk: async (): Promise<void> => this.shownWorkspace?.checkDisk()
    })
    this.watcher.start()
  }

  /** The editor panel; hidden until a skill opens. */
  get element(): HTMLElement {
    return this.panel.element
  }

  /**
   * Opens one skill file of a node in the editor, or focuses its tab.
   *
   * @param {{ node: SettingsNode; folder: string; path: string }} options - The node, its user skills folder (names the
   *   panel) and the file relative to that folder.
   * @returns {Promise<OpenInEditorOutcome>} `opened`, or the refusal the user should see.
   */
  async open({ node, folder, path }: { readonly node: SettingsNode; readonly folder: string; readonly path: string }): Promise<OpenInEditorOutcome> {
    await this.startEngineOnce()
    const workspace: EditorWorkspace = this.workspaceOf({ node, folder })
    const outcome: OpenInEditorOutcome = await workspace.open({ path })
    if (outcome.kind !== 'opened') return outcome
    this.shownWorkspace = workspace
    this.panel.showWorkspace({ workspace })
    this.panel.open()
    return outcome
  }

  /**
   * The text of a skill as the editor holds it, unsaved edits included; null when it is not open in the editor.
   *
   * @returns {string | null} The buffer, or null.
   */
  bufferText({ nodeId, path }: { readonly nodeId: NodeId; readonly path: string }): string | null {
    const workspace: EditorWorkspace | undefined = this.workspaceByNodeId.get(nodeId)
    const documentId: string | undefined = workspace?.documents().find((document) => document.path === path)?.documentId
    return documentId === undefined ? null : this.engine.readText({ documentId })
  }

  /** Hides the panel (Read mode); open skills, their edits and their tabs stay. */
  hide(): void {
    this.panel.close()
  }

  dispose(): void {
    this.watcher.dispose()
    for (const unsubscribe of this.unsubscribeEngine) unsubscribe()
    this.engine.dispose()
  }

  /** A file chosen in the panel's explorer or quick open, in the node the panel shows. */
  private async openInShownWorkspace({ path }: { readonly path: string }): Promise<void> {
    const outcome: OpenInEditorOutcome | undefined = await this.shownWorkspace?.open({ path })
    if (outcome !== undefined && outcome.kind !== 'opened') this.showNotice({ message: outcome.message })
    this.panel.render()
  }

  private async saveDocument({ documentId }: { readonly documentId: string }): Promise<void> {
    await this.workspaceHolding({ documentId })?.save({ documentId })
    this.panel.render()
  }

  private workspaceHolding({ documentId }: { readonly documentId: string }): EditorWorkspace | undefined {
    return [...this.workspaceByNodeId.values()].find((workspace: EditorWorkspace) => workspace.hasDocument({ documentId }))
  }

  private async startEngineOnce(): Promise<void> {
    if (this.isEngineStarted) return
    await this.engine.start({ host: this.panel.surfaceHost() })
    this.isEngineStarted = true
  }

  /** A node's workspace, keyed like a worktree (`nodeId:folder`), so the panel names it after the folder. */
  private workspaceOf({ node, folder }: { readonly node: SettingsNode; readonly folder: string }): EditorWorkspace {
    const known: EditorWorkspace | undefined = this.workspaceByNodeId.get(node.nodeId)
    if (known !== undefined) return known
    const source: UserSkillSource = new UserSkillSource({ bridge: this.bridge, nodeId: node.nodeId })
    const workspace: EditorWorkspace = new EditorWorkspace({
      key: `${node.nodeId}:${folder}`,
      files: source,
      listing: source,
      engine: this.engine,
      nodeLabel: node.label,
      onDocumentsChanged: (): void => this.panel.render()
    })
    this.workspaceByNodeId.set(node.nodeId, workspace)
    return workspace
  }
}
