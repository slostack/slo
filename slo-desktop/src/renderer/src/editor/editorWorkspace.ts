import {
  DesktopBridgeError,
  WORKSPACE_STAT_MAX_PATHS,
  type FileStamp,
  type FileVersion,
  type LineEnding,
  type ReadOnlyReason,
  type WorkspaceDirectoryListing,
  type WorkspaceFile,
  type WorkspaceFileIndex,
  type WorkspaceGitStatus,
  type WorkspaceHeadText,
  type WorkspaceStatItem
} from '../../../shared/contract'
import type { CodeEditorEngine, DiffSide, DiffViewLayout } from './codeEditorEngine'
import { EditorDocument, type DiskReadOutcome, type DocumentStatus, type WritePlan } from './editorDocument'
import { describeOpenFailure, describeSaveFailure, type OpenInEditorOutcome } from './editorIntent'
import type { FileListing, FileSource, HeadTextSource, WorkingTreeStatusSource } from './fileSource'
import { languageNameOf } from './languageName'
import { mapLineAcrossEdit } from './mapLine'

/** How long the quick-open index is reused before it is asked for again (114 §6.5.4). */
export const FILE_INDEX_CACHE_MS: number = 30_000
/**
 * 114.b.E: the disk poll (every 5 s) reads the git status again only once the last answer is this old, so the serial
 * helper runs `git status` at most this often for polling. Opening the panel or the Changes list, Refresh, a save and
 * an agent edit read it at once.
 */
export const GIT_STATUS_MAX_AGE_MS: number = 15_000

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
  /** 114.b.E: the file's line endings as last read (the status bar). Optional, so other document sources still fit. */
  readonly lineEnding?: LineEnding
}

/** A choice on the conflict banner. `compare` (114.a.6) shows the disk text beside the buffer and changes no state. */
export type ConflictChoice = 'overwrite' | 'reload' | 'keep_buffer' | 'compare'

// 114.a.6
/** The diff the workspace shows in place of its active file, as the panel draws its bar. */
export interface ShownDiff {
  /** `path: left label ↔ right label`. */
  readonly title: string
  readonly layout: DiffViewLayout
}

/** A diff shown in the engine: what it compares, and the document a Compare belongs to (null for a HEAD diff). */
interface WorkspaceDiff {
  readonly title: string
  readonly original: DiffSide
  readonly modified: DiffSide
  readonly comparedDocumentId: string | null
}

const NO_HISTORY_MESSAGE: string = 'This editor has no version history to compare with.'
const WORKING_TREE_LABEL: string = 'Working tree'
const DELETED_LABEL: string = 'Deleted'

export interface EditorWorkspaceOptions {
  /** `nodeId + ':' + projectPath` of the worktree (D9). */
  readonly key: string
  readonly files: FileSource
  readonly listing: FileListing
  /** HEAD text for "Open diff in editor" (114.a.6). Absent: diff requests are unsupported. */
  readonly history?: HeadTextSource
  readonly engine: CodeEditorEngine
  /** The node's label, for the "too old" and "disconnected" notices. */
  readonly nodeLabel: string
  /** Milliseconds clock for the index cache. */
  readonly now?: () => number
  /** Whether the worktree's node answers now. While it does not, saves and disk checks wait (114 §6.10). */
  readonly isConnected?: () => boolean
  /** Called after a document's tab state changed without a user click (a save finished, the disk changed). */
  readonly onDocumentsChanged?: () => void
  // 114.b.E
  /** The worktree's git status (branch, explorer markers, Changes list). Absent: the editor shows none. */
  readonly gitStatus?: WorkingTreeStatusSource
  /** The worktree's folder on its node, for the panel header. Absent: the header names the key's last folder only. */
  readonly worktreePath?: string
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
  /** The worktree's folder on its node; null when the owner did not name it. */
  readonly worktreePath: string | null
  private readonly files: FileSource
  private readonly listing: FileListing
  private readonly history: HeadTextSource | undefined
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
  /** The diff shown in place of the active file (114.a.6); null while the active file shows. */
  private diff: WorkspaceDiff | null = null
  /** The diff layout the user last chose in this worktree. */
  private diffLayout: DiffViewLayout = 'side_by_side'
  private readonly gitStatusSource: WorkingTreeStatusSource | undefined
  /** The last git status the source gave; null before the first answer. A failed read keeps it. */
  private lastGitStatus: WorkspaceGitStatus | null = null
  /** When the last read finished (answered or failed); null before the first. */
  private gitStatusReadAtMs: number | null = null
  /** The read in flight; null when none. */
  private gitStatusReading: Promise<void> | null = null
  /** The one read queued behind the one in flight (which may predate the change that asked); null when none. */
  private gitStatusFollowing: Promise<void> | null = null

  constructor({
    key,
    files,
    listing,
    history,
    engine,
    nodeLabel,
    now = (): number => Date.now(),
    isConnected = (): boolean => true,
    onDocumentsChanged = (): void => undefined,
    gitStatus,
    worktreePath
  }: EditorWorkspaceOptions) {
    this.key = key
    this.worktreePath = worktreePath ?? null
    this.gitStatusSource = gitStatus
    this.files = files
    this.listing = listing
    this.history = history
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
    this.showActiveDocument()
  }

  /** Shows a file's tab; a diff shown in its place closes. */
  activate({ documentId }: { readonly documentId: string }): void {
    if (!this.openDocuments.has(documentId)) return
    this.activeId = documentId
    this.showActiveDocument()
  }

  /** Shows this workspace's active file (or its diff) in the engine, after another worktree was shown. */
  showActive(): void {
    if (this.diff === null) this.engine.showDocument({ documentId: this.activeId })
    else this.drawDiff({ diff: this.diff })
  }

  // 114.a.6
  /**
   * "Open diff in editor": shows the file's HEAD version beside its working text. The working side is the open
   * tab's buffer when the file is open (so unsaved edits show), else the disk text. HEAD without the file gives an
   * empty left side titled "Not in HEAD". When HEAD has no usable text (no repository, over 1 MiB, binary) the file
   * opens instead, with a note saying so.
   *
   * @returns {Promise<OpenInEditorOutcome>} `opened` (with a note for the file-only fallback), or the refusal.
   */
  async showDiffAgainstHead({ path }: { readonly path: string }): Promise<OpenInEditorOutcome> {
    if (this.history === undefined) return { kind: 'unsupported', message: NO_HISTORY_MESSAGE }
    let head: WorkspaceHeadText
    try {
      head = await this.history.readHeadText({ path })
    } catch (error: unknown) {
      return describeOpenFailure({ error, path, nodeLabel: this.nodeLabel })
    }
    const fileOnlyNote: string | null = fileOnlyNoteOf({ head })
    if (fileOnlyNote !== null) {
      const outcome: OpenInEditorOutcome = await this.open({ path })
      return outcome.kind === 'opened' ? { kind: 'opened', note: fileOnlyNote } : outcome
    }
    const working: DiffSide & { readonly path: string } | OpenInEditorOutcome = await this.workingSideOf({ path, head })
    if ('kind' in working) return working
    const languageName: string | null = languageNameOf({ path: working.path })
    this.showDiff({
      diff: {
        title: diffTitleOf({ path: working.path, originalLabel: head.existsInHead ? 'HEAD' : 'Not in HEAD', modifiedLabel: working.label }),
        original: { text: head.text ?? '', languageName, label: head.existsInHead ? 'HEAD' : 'Not in HEAD' },
        modified: { text: working.text, languageName, label: working.label },
        comparedDocumentId: null
      }
    })
    return { kind: 'opened' }
  }

  /** The text of a file as it is on disk now (an edit row's context). Rejects like a read. */
  async readDiskText({ path }: { readonly path: string }): Promise<string> {
    return (await this.files.read({ path })).text
  }

  /** The diff shown in place of the active file, for the panel's bar; null while the file shows. */
  shownDiff(): ShownDiff | null {
    return this.diff === null ? null : { title: this.diff.title, layout: this.diffLayout }
  }

  /** The diff bar's Inline / Side by side button. The choice stays for this worktree's later diffs. */
  switchDiffLayout(): void {
    this.diffLayout = this.diffLayout === 'side_by_side' ? 'inline' : 'side_by_side'
    if (this.diff !== null) this.drawDiff({ diff: this.diff })
  }

  /** The diff bar's Close button: back to the active file. */
  closeDiff(): void {
    if (this.diff !== null) this.showActiveDocument()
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
   * Applies a choice of the conflict banner. Compare (114.a.6) shows the disk text beside the buffer and keeps the
   * conflict; every other choice closes that comparison. Overwrite writes the buffer against the disk version the banner named;
   * Reload replaces the buffer with the disk text read when the conflict was found; Keep buffer keeps the text of a
   * deleted file for a later save that recreates it. The panel asks before a Reload discards unsaved text.
   */
  async resolveConflict({ documentId, choice }: { readonly documentId: string; readonly choice: ConflictChoice }): Promise<void> {
    const document: EditorDocument | undefined = this.openDocuments.get(documentId)
    if (document === undefined) return
    if (choice === 'compare') {
      this.compareWithDisk({ document })
      return
    }
    if (this.diff?.comparedDocumentId === documentId) this.showActiveDocument()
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
   * failed stat or read changes nothing; the next poll asks again. 114.b.E: then reads the git status again when the
   * last answer is {@link GIT_STATUS_MAX_AGE_MS} old.
   */
  async checkDisk(): Promise<void> {
    if (!this.isConnected()) return
    await this.checkOpenDocuments()
    if (this.isGitStatusOutdated()) await this.refreshGitStatus()
  }

  // 114.b.E
  /** The last git status read; null before the first answer or for a source without git status. */
  gitStatus(): WorkspaceGitStatus | null {
    return this.lastGitStatus
  }

  /**
   * Reads the git status and redraws through `onDocumentsChanged`. A read already in flight may have been sent before
   * the change that asks now (a save), so one more read is queued behind it; every caller meanwhile shares that one.
   * Never rejects: a failed read keeps the last answer. Nothing happens for a source without git status.
   *
   * @returns {Promise<void>} Settles once a read sent after this call has finished.
   */
  refreshGitStatus(): Promise<void> {
    const source: WorkingTreeStatusSource | undefined = this.gitStatusSource
    if (source === undefined) return Promise.resolve()
    const running: Promise<void> | null = this.gitStatusReading
    if (running === null) return this.startGitStatusRead({ source })
    this.gitStatusFollowing ??= running.then((): Promise<void> => {
      this.gitStatusFollowing = null
      return this.gitStatusReading ?? this.startGitStatusRead({ source })
    })
    return this.gitStatusFollowing
  }

  /** Stats the open files and reloads or marks the ones the disk changed (the first half of {@link checkDisk}). */
  private async checkOpenDocuments(): Promise<void> {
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

  /** Forgets the explorer listings and the index, and reads the git status again (the explorer's Refresh button). */
  refreshListings(): void {
    this.directoryListings.clear()
    this.fileIndex = null
    void this.refreshGitStatus()
  }

  /** The active file in the engine; any diff shown in its place closes. */
  private showActiveDocument(): void {
    this.diff = null
    this.engine.showDocument({ documentId: this.activeId })
  }

  private showDiff({ diff }: { readonly diff: WorkspaceDiff }): void {
    this.diff = diff
    this.drawDiff({ diff })
    this.onDocumentsChanged()
  }

  private drawDiff({ diff }: { readonly diff: WorkspaceDiff }): void {
    this.engine.showDiff({ original: diff.original, modified: diff.modified, layout: this.diffLayout })
  }

  /** Compare on the conflict banner: the disk text the conflict found (left) beside the buffer (right). */
  private compareWithDisk({ document }: { readonly document: EditorDocument }): void {
    const disk: WorkspaceFile | null = document.conflictDiskFile()
    if (disk === null) return
    const languageName: string | null = languageNameOf({ path: document.path })
    this.showDiff({
      diff: {
        title: diffTitleOf({ path: document.path, originalLabel: 'On disk', modifiedLabel: 'Your changes' }),
        original: { text: disk.text, languageName, label: 'On disk' },
        modified: { text: this.engine.readText({ documentId: document.documentId }), languageName, label: 'Your changes' },
        comparedDocumentId: document.documentId
      }
    })
  }

  /**
   * The right side of a HEAD diff: the open tab's buffer, else the disk text. A file deleted from the working tree
   * but still in HEAD is an empty side titled "Deleted".
   */
  private async workingSideOf({
    path,
    head
  }: {
    readonly path: string
    readonly head: WorkspaceHeadText
  }): Promise<(DiffSide & { readonly path: string }) | OpenInEditorOutcome> {
    const knownId: string | undefined = this.documentIdBySpelling.get(path)
    const known: EditorDocument | undefined = knownId === undefined ? undefined : this.openDocuments.get(knownId)
    if (known !== undefined) return this.bufferSideOf({ document: known })
    let file: WorkspaceFile
    try {
      file = await this.files.read({ path })
    } catch (error: unknown) {
      if (isMissing({ error }) && head.existsInHead) return { path: head.path, text: '', languageName: null, label: DELETED_LABEL }
      return describeOpenFailure({ error, path, nodeLabel: this.nodeLabel })
    }
    const open: EditorDocument | undefined = this.openDocuments.get(`${this.key}:${file.path}`)
    return open === undefined ? { path: file.path, text: file.text, languageName: null, label: WORKING_TREE_LABEL } : this.bufferSideOf({ document: open })
  }

  private bufferSideOf({ document }: { readonly document: EditorDocument }): DiffSide & { readonly path: string } {
    return { path: document.path, text: this.engine.readText({ documentId: document.documentId }), languageName: null, label: WORKING_TREE_LABEL }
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
    let isSaved: boolean = false
    try {
      const version: FileVersion = await this.files.write({ path: document.path, text, ...plan })
      document.saveSucceeded({ version, contentVersion })
      isSaved = true
    } catch (error: unknown) {
      if (isConflict({ error })) await this.showConflict({ document })
      else document.saveFailed({ message: describeSaveFailure({ error, name: document.name, readOnlyReason: document.readOnlyReason }) })
    }
    this.onDocumentsChanged()
    // 114.b.E: the save changed how the file differs from HEAD.
    if (isSaved) await this.refreshGitStatus()
  }

  // 114.b.E
  private isGitStatusOutdated(): boolean {
    return this.gitStatusReadAtMs === null || this.now() - this.gitStatusReadAtMs >= GIT_STATUS_MAX_AGE_MS
  }

  private startGitStatusRead({ source }: { readonly source: WorkingTreeStatusSource }): Promise<void> {
    this.gitStatusReading = this.readGitStatus({ source }).finally((): void => {
      this.gitStatusReading = null
    })
    return this.gitStatusReading
  }

  private async readGitStatus({ source }: { readonly source: WorkingTreeStatusSource }): Promise<void> {
    try {
      this.lastGitStatus = await source.readGitStatus()
    } catch {
      // Markers are a hint; the last answer stays until a read succeeds.
    }
    this.gitStatusReadAtMs = this.now()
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

// 114.a.6
/** Why a HEAD diff falls back to the file alone, or null when HEAD has text to compare (or none at all). */
function fileOnlyNoteOf({ head }: { readonly head: WorkspaceHeadText }): string | null {
  if (head.reason === 'not_a_repository') return 'No git repository here; showing the file only.'
  if (head.reason === 'over_limit') return 'HEAD version is larger than 1 MiB; showing the file only.'
  if (head.isBinary) return 'Binary file; showing the file only.'
  return null
}

function diffTitleOf({ path, originalLabel, modifiedLabel }: { readonly path: string; readonly originalLabel: string; readonly modifiedLabel: string }): string {
  return `${path}: ${originalLabel} ↔ ${modifiedLabel}`
}
