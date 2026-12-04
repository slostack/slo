import {
  DesktopBridgeError,
  WORKSPACE_STAT_MAX_PATHS,
  type FileStamp,
  type FileVersion,
  type ReadOnlyReason,
  type WorkspaceDirectoryListing,
  type WorkspaceFile,
  type WorkspaceFileIndex,
  type WorkspaceStatItem
} from '../../../shared/contract'
import type { CodeEditorEngine } from './codeEditorEngine'
import { EditorDocument, type DiskReadOutcome, type DocumentStatus, type WritePlan } from './editorDocument'
import { describeOpenFailure, describeSaveFailure, type OpenInEditorOutcome } from './editorIntent'
import type { FileListing, FileSource } from './fileSource'
import { languageNameOf } from './languageName'
import { mapLineAcrossEdit } from './mapLine'

/** How long the quick-open index is reused before it is asked for again (114 §6.5.4). */
export const FILE_INDEX_CACHE_MS: number = 30_000

/** One open file as the panel reads it. `EditorDocument` is the implementation and owns every transition. */
export interface OpenDocument {
  /** Workspace key + ':' + normalised path, so two spellings of one file are one document. */
  readonly documentId: string
  /** Normalised, relative, posix, as the helper returned it. */
  readonly path: string
  /** The last name of the path. */
  readonly name: string
  readonly version: FileVersion
  /** What the helper and main allow. A read-only document never saves. */
  readonly isEditable: boolean
  readonly readOnlyReason: ReadOnlyReason | null
  readonly status: DocumentStatus
  /** Whether closing the tab would lose text the disk does not have. */
  readonly hasUnsavedChanges: boolean
}

/** A choice on the conflict banner. 114.a.6 adds `compare`. */
export type ConflictChoice = 'overwrite' | 'reload' | 'keep_buffer'

export interface EditorWorkspaceOptions {
  /** `nodeId + ':' + projectPath` of the worktree (D9). */
  readonly key: string
  readonly files: FileSource
  readonly listing: FileListing
  readonly engine: CodeEditorEngine
  /** The node's label, for the "too old" and "disconnected" notices. */
  readonly nodeLabel: string
  /** Milliseconds clock for the index cache. */
  readonly now?: () => number
  /** Whether the worktree's node answers now. While it does not, saves and disk checks wait (114 §6.10). */
  readonly isConnected?: () => boolean
  /** Called after a document's tab state changed without a user click (a save finished, the disk changed). */
  readonly onDocumentsChanged?: () => void
}

/**
 * The open files of one worktree: which are open, which is active, their edit state, and the explorer and
 * quick-open caches.
 *
 * WHAT: Opens files through its `FileSource`, tells the engine to create, show, reload and close their views, saves
 * them, checks them against the disk, and turns failures into the outcomes the user sees. Each document's state
 * machine is its {@link EditorDocument}; this class does the I/O that machine asks for.
 * WHO: `EditorController` holds one per worktree and shows the one of the viewed session.
 * WHEN: For the window's lifetime; documents stay open while another worktree is shown.
 */
export class EditorWorkspace {
  readonly key: string
  readonly nodeLabel: string
  private readonly files: FileSource
  private readonly listing: FileListing
  private readonly engine: CodeEditorEngine
  private readonly now: () => number
  private readonly isConnectedNow: () => boolean
  private readonly onDocumentsChanged: () => void
  /** Insertion order is tab order. */
  private readonly openDocuments: Map<string, EditorDocument> = new Map()
  /** Each spelling the user typed, mapped to the document it named, so a reopen needs no read. */
  private readonly documentIdBySpelling: Map<string, string> = new Map()
  private activeId: string | null = null
  private readonly directoryListings: Map<string, Promise<WorkspaceDirectoryListing>> = new Map()
  private fileIndex: { readonly loadedAtMs: number; readonly index: Promise<WorkspaceFileIndex> } | null = null

  constructor({
    key,
    files,
    listing,
    engine,
    nodeLabel,
    now = (): number => Date.now(),
    isConnected = (): boolean => true,
    onDocumentsChanged = (): void => undefined
  }: EditorWorkspaceOptions) {
    this.key = key
    this.files = files
    this.listing = listing
    this.engine = engine
    this.nodeLabel = nodeLabel
    this.now = now
    this.isConnectedNow = isConnected
    this.onDocumentsChanged = onDocumentsChanged
  }

  /**
   * Opens the file, or focuses its tab when it is already open, then reveals `line`.
   *
   * @returns {Promise<OpenInEditorOutcome>} `opened`; `refused` with the user text (including `not_a_file` for
   * a folder, which the controller shows in the explorer); or `unsupported` for a helper that is too old.
   */
  async open({ path, line }: { readonly path: string; readonly line?: number }): Promise<OpenInEditorOutcome> {
    const knownId: string | undefined = this.documentIdBySpelling.get(path)
    if (knownId !== undefined && this.openDocuments.has(knownId)) return this.focus({ documentId: knownId, line })
    let file: WorkspaceFile
    try {
      file = await this.files.read({ path })
    } catch (error: unknown) {
      return describeOpenFailure({ error, path, nodeLabel: this.nodeLabel })
    }
    const documentId: string = `${this.key}:${file.path}`
    this.documentIdBySpelling.set(path, documentId)
    if (!this.openDocuments.has(documentId)) this.addDocument({ documentId, file })
    return this.focus({ documentId, line })
  }

  /** Closes a tab, unsaved text included (the panel asks first); the next tab (or the previous one) becomes active. */
  close({ documentId }: { readonly documentId: string }): void {
    if (!this.openDocuments.has(documentId)) return
    const ids: string[] = [...this.openDocuments.keys()]
    const index: number = ids.indexOf(documentId)
    this.openDocuments.delete(documentId)
    this.engine.closeDocument({ documentId })
    if (this.activeId !== documentId) return
    this.activeId = ids[index + 1] ?? ids[index - 1] ?? null
    this.engine.showDocument({ documentId: this.activeId })
  }

  activate({ documentId }: { readonly documentId: string }): void {
    if (!this.openDocuments.has(documentId)) return
    this.activeId = documentId
    this.engine.showDocument({ documentId })
  }

  /** Shows this workspace's active file in the engine, after another worktree was shown. */
  showActive(): void {
    this.engine.showDocument({ documentId: this.activeId })
  }

  documents(): readonly OpenDocument[] {
    return [...this.openDocuments.values()]
  }

  activeDocumentId(): string | null {
    return this.activeId
  }

  activeDocument(): OpenDocument | null {
    return this.activeId === null ? null : (this.openDocuments.get(this.activeId) ?? null)
  }

  hasDocument({ documentId }: { readonly documentId: string }): boolean {
    return this.openDocuments.has(documentId)
  }

  /** Whether the worktree's node answers now; saves wait while it does not. */
  isConnected(): boolean {
    return this.isConnectedNow()
  }

  // 114.a.5
  /** The engine reports an edit (or undo) of one document. Redraws only when its clean/dirty state flipped. */
  contentChanged({ documentId }: { readonly documentId: string }): void {
    const document: EditorDocument | undefined = this.openDocuments.get(documentId)
    if (document === undefined) return
    if (document.contentChanged({ contentVersion: this.engine.contentVersion({ documentId }) })) this.onDocumentsChanged()
  }

  /**
   * ⌘S: saves the document against the version it was loaded from. Nothing happens for a read-only or clean
   * document, during a conflict (only Overwrite writes over one) or while the node is disconnected. Never throws:
   * a conflict becomes the banner, any other failure the document's failed state with the buffer kept.
   */
  async save({ documentId }: { readonly documentId: string }): Promise<void> {
    const document: EditorDocument | undefined = this.openDocuments.get(documentId)
    if (document === undefined || !this.isConnected()) return
    const plan: WritePlan | null = document.beginSave()
    if (plan !== null) await this.write({ document, plan })
  }

  /**
   * Applies a choice of the conflict banner. Overwrite writes the buffer against the disk version the banner named;
   * Reload replaces the buffer with the disk text read when the conflict was found; Keep buffer keeps the text of a
   * deleted file for a later save that recreates it. The panel asks before a Reload discards unsaved text.
   */
  async resolveConflict({ documentId, choice }: { readonly documentId: string; readonly choice: ConflictChoice }): Promise<void> {
    const document: EditorDocument | undefined = this.openDocuments.get(documentId)
    if (document === undefined) return
    if (choice === 'keep_buffer') {
      document.keepBuffer()
      this.onDocumentsChanged()
      return
    }
    if (choice === 'reload') {
      const diskFile: WorkspaceFile | null = document.conflictDiskFile()
      if (diskFile !== null) this.applyDiskFile({ document, file: diskFile })
      this.onDocumentsChanged()
      return
    }
    if (!this.isConnected()) return
    const plan: WritePlan | null = document.beginOverwrite()
    if (plan !== null) await this.write({ document, plan })
  }

  /**
   * One poll (114 §6.6): stats up to 32 open files at once; a changed stamp reads that file, then a clean document
   * reloads silently with the caret kept near the same content and any other becomes a conflict. Every answer is
   * checked against the document's version when the request was sent, so a save that landed meanwhile wins. A
   * failed stat or read changes nothing; the next poll asks again.
   */
  async checkDisk(): Promise<void> {
    if (!this.isConnected()) return
    const watched: { readonly document: EditorDocument; readonly versionAtSend: FileVersion }[] = [...this.openDocuments.values()]
      .filter((document: EditorDocument): boolean => document.status.kind !== 'saving')
      .slice(0, WORKSPACE_STAT_MAX_PATHS)
      .map((document: EditorDocument) => ({ document, versionAtSend: document.version }))
    if (watched.length === 0) return
    const items: readonly WorkspaceStatItem[] | null = await this.files
      .stat({ paths: watched.map(({ document }) => document.path) })
      .catch((): null => null)
    if (items === null) return
    for (const [index, { document, versionAtSend }] of watched.entries()) {
      const stamp: FileStamp | 'deleted' | null = stampOf({ item: items[index] })
      if (stamp === null || !this.openDocuments.has(document.documentId)) continue
      if (document.stampObserved({ stamp, versionAtSend }) === 'read') await this.readChangedFile({ document })
    }
    this.onDocumentsChanged()
  }

  /** One folder, listed once and kept until {@link refreshListings}. A failed listing is not kept. */
  listDirectory({ directory }: { readonly directory: string }): Promise<WorkspaceDirectoryListing> {
    const cached: Promise<WorkspaceDirectoryListing> | undefined = this.directoryListings.get(directory)
    if (cached !== undefined) return cached
    const listing: Promise<WorkspaceDirectoryListing> = this.listing.listDirectory({ directory })
    this.directoryListings.set(directory, listing)
    listing.catch((): void => void this.directoryListings.delete(directory))
    return listing
  }

  /** The quick-open index, reused for {@link FILE_INDEX_CACHE_MS}. A failed index is not kept. */
  listFiles(): Promise<WorkspaceFileIndex> {
    const nowMs: number = this.now()
    if (this.fileIndex !== null && nowMs - this.fileIndex.loadedAtMs < FILE_INDEX_CACHE_MS) return this.fileIndex.index
    const index: Promise<WorkspaceFileIndex> = this.listing.listFiles()
    this.fileIndex = { loadedAtMs: nowMs, index }
    index.catch((): void => {
      this.fileIndex = null
    })
    return index
  }

  /** Forgets the explorer listings and the index (the explorer's Refresh button). */
  refreshListings(): void {
    this.directoryListings.clear()
    this.fileIndex = null
  }

  private addDocument({ documentId, file }: { readonly documentId: string; readonly file: WorkspaceFile }): void {
    this.engine.openDocument({ documentId, text: file.text, languageName: languageNameOf({ path: file.path }), isReadOnly: !file.isEditable })
    this.openDocuments.set(documentId, new EditorDocument({ documentId, file, contentVersion: this.engine.contentVersion({ documentId }) }))
  }

  private focus({ documentId, line }: { readonly documentId: string; readonly line?: number }): OpenInEditorOutcome {
    this.activate({ documentId })
    if (line !== undefined) this.engine.revealLine({ documentId, line })
    return { kind: 'opened' }
  }

  /** Sends the buffer as it is now and tells the document the outcome. A conflict reads the disk once for the banner. */
  private async write({ document, plan }: { readonly document: EditorDocument; readonly plan: WritePlan }): Promise<void> {
    const { documentId } = document
    const text: string = this.engine.readText({ documentId })
    const contentVersion: number = this.engine.contentVersion({ documentId })
    this.onDocumentsChanged()
    try {
      const version: FileVersion = await this.files.write({ path: document.path, text, ...plan })
      document.saveSucceeded({ version, contentVersion })
    } catch (error: unknown) {
      if (isConflict({ error })) await this.showConflict({ document })
      else document.saveFailed({ message: describeSaveFailure({ error, name: document.name, readOnlyReason: document.readOnlyReason }) })
    }
    this.onDocumentsChanged()
  }

  /** Reads what the disk has now so the banner can name it; a missing file is the deleted banner. */
  private async showConflict({ document }: { readonly document: EditorDocument }): Promise<void> {
    try {
      document.conflictFound({ disk: await this.files.read({ path: document.path }) })
    } catch (error: unknown) {
      if (isMissing({ error })) document.conflictFound({ disk: 'deleted' })
      else document.saveFailed({ message: describeSaveFailure({ error, name: document.name, readOnlyReason: document.readOnlyReason }) })
    }
  }

  /** Reads a file whose stamp changed and lets the document decide: reload, conflict, or nothing. */
  private async readChangedFile({ document }: { readonly document: EditorDocument }): Promise<void> {
    const versionAtSend: FileVersion = document.version
    let file: WorkspaceFile
    try {
      file = await this.files.read({ path: document.path })
    } catch (error: unknown) {
      if (isMissing({ error })) document.stampObserved({ stamp: 'deleted', versionAtSend })
      return
    }
    if (!this.openDocuments.has(document.documentId)) return
    const outcome: DiskReadOutcome = document.diskRead({ file, versionAtSend })
    if (outcome.kind === 'reload') this.applyDiskFile({ document, file: outcome.file })
  }

  /** Replaces the buffer with the disk text as one undoable edit, keeping the caret near the same content. */
  private applyDiskFile({ document, file }: { readonly document: EditorDocument; readonly file: WorkspaceFile }): void {
    const { documentId } = document
    const oldText: string = this.engine.readText({ documentId })
    this.engine.replaceText({ documentId, text: file.text, mapLine: (line: number): number => mapLineAcrossEdit({ oldText, newText: file.text, line }) })
    this.engine.setReadOnly({ documentId, isReadOnly: !file.isEditable })
    document.reloaded({ file, contentVersion: this.engine.contentVersion({ documentId }) })
  }
}

/** A stat item as a stamp; `deleted` for a missing file; null for any other per-path failure (left for the next poll). */
function stampOf({ item }: { readonly item: WorkspaceStatItem | undefined }): FileStamp | 'deleted' | null {
  if (item?.outcome === 'ok') return item.stamp
  return item?.error?.code === 'file_not_found' ? 'deleted' : null
}

/** The helper refused a write because the disk is not the version it named; a vanished file counts too. */
function isConflict({ error }: { readonly error: unknown }): boolean {
  return error instanceof DesktopBridgeError && (error.code === 'file_changed' || error.code === 'file_not_found')
}

function isMissing({ error }: { readonly error: unknown }): boolean {
  return error instanceof DesktopBridgeError && error.code === 'file_not_found'
}
