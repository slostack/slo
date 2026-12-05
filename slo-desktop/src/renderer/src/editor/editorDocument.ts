import type { FileStamp, FileVersion, LineEnding, ReadOnlyReason, WorkspaceFile, WritePrecondition } from '../../../shared/contract'

/**
 * Where one open file stands (114 §6.5.3, §6.6). A document is created from a finished read, so it never shows a
 * loading state.
 */
export type DocumentStatus =
  | { readonly kind: 'clean' }
  | { readonly kind: 'dirty' }
  | { readonly kind: 'saving' }
  | { readonly kind: 'conflict'; readonly diskVersion: FileVersion | 'deleted' }
  | { readonly kind: 'failed'; readonly message: string }

/** The precondition of one write: the exact version it replaces, or that no file exists (D13). */
export type WritePlan =
  | { readonly precondition: Extract<WritePrecondition, 'version_matches'>; readonly expectedVersion: FileVersion }
  | { readonly precondition: Extract<WritePrecondition, 'must_not_exist'> }

/** What the workspace must do with a file it read after the disk changed. */
export type DiskReadOutcome = { readonly kind: 'none' } | { readonly kind: 'reload'; readonly file: WorkspaceFile }

/** How a stat answer for this document is handled: ignored, or followed by one read of the file. */
export type StampReaction = 'none' | 'read'

/**
 * One open file's state machine (114 §6.6), the single owner of its transitions. Pure: no DOM, no engine, no I/O.
 *
 * WHAT: Tracks the disk version the buffer is based on, whether the buffer differs from it (by the engine's
 * content version, so an undo back to the saved text is clean), and the save / conflict / failure states.
 * WHO: `EditorWorkspace` tells it what happened (an edit, a save request and its outcome, a disk observation, a
 * conflict choice), does the I/O it asks for, and reads {@link status}.
 * WHEN: From the read that opened the file until its tab closes.
 */
export class EditorDocument {
  readonly documentId: string
  private file: {
    readonly path: string
    readonly version: FileVersion
    readonly isEditable: boolean
    readonly readOnlyReason: ReadOnlyReason | null
    readonly lineEnding: LineEnding
  }
  private currentStatus: DocumentStatus = { kind: 'clean' }
  /** The engine content version whose text equals the disk at {@link version}. */
  private savedContentVersion: number
  /** The engine content version the user sees now. */
  private currentContentVersion: number
  /** True after the user kept the buffer of a file deleted on disk: the next save recreates it (`must_not_exist`). */
  private isMissingOnDisk: boolean = false
  /** The disk side of a conflict, read once when it was found: Reload applies it, 114.a.6's Compare shows it. Null when deleted. */
  private diskFileOfConflict: WorkspaceFile | null = null

  constructor({ documentId, file, contentVersion }: { readonly documentId: string; readonly file: WorkspaceFile; readonly contentVersion: number }) {
    this.documentId = documentId
    this.file = file
    this.savedContentVersion = contentVersion
    this.currentContentVersion = contentVersion
  }

  /** Normalised, relative, posix, as the helper returned it. */
  get path(): string {
    return this.file.path
  }

  /** The last name of the path, for user-visible text. */
  get name(): string {
    return this.file.path.slice(this.file.path.lastIndexOf('/') + 1)
  }

  /** The disk version the buffer is based on. */
  get version(): FileVersion {
    return this.file.version
  }

  get isEditable(): boolean {
    return this.file.isEditable
  }

  get readOnlyReason(): ReadOnlyReason | null {
    return this.file.readOnlyReason
  }

  // 114.b.E
  /** The line endings the file had when it was last read from disk (the status bar's EOL). */
  get lineEnding(): LineEnding {
    return this.file.lineEnding
  }

  get status(): DocumentStatus {
    return this.currentStatus
  }

  /** Whether closing the tab would lose text the disk does not have. */
  get hasUnsavedChanges(): boolean {
    return this.currentContentVersion !== this.savedContentVersion || this.isMissingOnDisk
  }

  /** The file as the disk had it when the current conflict was found; null without a conflict or for a deleted file. */
  conflictDiskFile(): WorkspaceFile | null {
    return this.diskFileOfConflict
  }

  /**
   * The user edited (or undid). Clean and dirty follow the content version; a failure becomes dirty again; a save or
   * a conflict keeps its state.
   *
   * @returns {boolean} Whether {@link status} changed, so callers redraw only then (this runs on every keystroke).
   */
  contentChanged({ contentVersion }: { readonly contentVersion: number }): boolean {
    this.currentContentVersion = contentVersion
    const kind: DocumentStatus['kind'] = this.currentStatus.kind
    if (kind === 'saving' || kind === 'conflict') return false
    return this.settle()
  }

  /**
   * ⌘S. Starts a save of an editable document with unsaved changes.
   *
   * @returns {WritePlan | null} The write's precondition, or null when there is nothing to do: read-only, clean,
   * already saving, or in a conflict (only Overwrite may write over a conflict).
   */
  beginSave(): WritePlan | null {
    const kind: DocumentStatus['kind'] = this.currentStatus.kind
    if (!this.isEditable || !this.hasUnsavedChanges || kind === 'saving' || kind === 'conflict') return null
    this.currentStatus = { kind: 'saving' }
    return this.isMissingOnDisk ? { precondition: 'must_not_exist' } : { precondition: 'version_matches', expectedVersion: this.version }
  }

  /**
   * Overwrite on the conflict banner: write against the disk version the user chose to replace (or recreate a
   * deleted file). A second agent edit meanwhile makes the helper refuse it, which is a new conflict.
   *
   * @returns {WritePlan | null} The precondition, or null without a conflict.
   */
  beginOverwrite(): WritePlan | null {
    if (this.currentStatus.kind !== 'conflict') return null
    const { diskVersion } = this.currentStatus
    this.currentStatus = { kind: 'saving' }
    return diskVersion === 'deleted' ? { precondition: 'must_not_exist' } : { precondition: 'version_matches', expectedVersion: diskVersion }
  }

  /** The write landed. `contentVersion` is the one whose text was sent; typing since then keeps the document dirty. */
  saveSucceeded({ version, contentVersion }: { readonly version: FileVersion; readonly contentVersion: number }): void {
    this.file = { ...this.file, version }
    this.savedContentVersion = contentVersion
    this.isMissingOnDisk = false
    this.diskFileOfConflict = null
    this.currentStatus = { kind: 'clean' }
    this.settle()
  }

  /** The write failed for a reason other than a conflict. The buffer and its dirty dot stay. */
  saveFailed({ message }: { readonly message: string }): void {
    this.currentStatus = { kind: 'failed', message }
  }

  /** The disk holds something else than the buffer's version: show the banner with what the disk has. */
  conflictFound({ disk }: { readonly disk: WorkspaceFile | 'deleted' }): void {
    this.diskFileOfConflict = disk === 'deleted' ? null : disk
    this.currentStatus = { kind: 'conflict', diskVersion: disk === 'deleted' ? 'deleted' : disk.version }
  }

  /** Keep buffer on the deleted-file banner: the text stays, unsaved, and the next save recreates the file. */
  keepBuffer(): void {
    if (this.currentStatus.kind !== 'conflict' || this.currentStatus.diskVersion !== 'deleted') return
    this.isMissingOnDisk = true
    this.diskFileOfConflict = null
    this.currentStatus = { kind: 'dirty' }
  }

  /** The engine now shows `file`'s text (a silent reload, or Reload on the banner), as content version `contentVersion`. */
  reloaded({ file, contentVersion }: { readonly file: WorkspaceFile; readonly contentVersion: number }): void {
    this.file = file
    this.savedContentVersion = contentVersion
    this.currentContentVersion = contentVersion
    this.isMissingOnDisk = false
    this.diskFileOfConflict = null
    this.currentStatus = { kind: 'clean' }
  }

  /**
   * A poll's stat answer. `versionAtSend` is this document's version when the stat was sent; an answer for an older
   * version (a save landed meanwhile) is dropped. A deleted file shows the deleted banner at once.
   *
   * @returns {StampReaction} `read` when the stamp differs and the file must be read to know what changed.
   */
  stampObserved({ stamp, versionAtSend }: { readonly stamp: FileStamp | 'deleted'; readonly versionAtSend: FileVersion }): StampReaction {
    if (!this.isStillAt({ versionAtSend }) || this.currentStatus.kind === 'saving') return 'none'
    if (stamp === 'deleted') {
      const isAlreadyKnown: boolean = this.isMissingOnDisk || (this.currentStatus.kind === 'conflict' && this.currentStatus.diskVersion === 'deleted')
      if (!isAlreadyKnown) this.conflictFound({ disk: 'deleted' })
      return 'none'
    }
    const knownDiskStamp: FileStamp | null = this.knownDiskStamp()
    const isKnown: boolean = knownDiskStamp !== null && knownDiskStamp.mtimeNs === stamp.mtimeNs && knownDiskStamp.sizeBytes === stamp.sizeBytes
    return isKnown ? 'none' : 'read'
  }

  /**
   * The file read after a stamp changed. Equal bytes only adopt the new stamp (a touch, or an agent that reverted
   * its edit). A clean document reloads; any other state (the user typed while the read was in flight) is a
   * conflict, never a replace.
   *
   * @returns {DiskReadOutcome} `reload` with the file when the workspace should replace the text.
   */
  diskRead({ file, versionAtSend }: { readonly file: WorkspaceFile; readonly versionAtSend: FileVersion }): DiskReadOutcome {
    if (!this.isStillAt({ versionAtSend }) || this.currentStatus.kind === 'saving') return { kind: 'none' }
    if (!this.isMissingOnDisk && file.version.sha256 === this.version.sha256) {
      this.file = { ...this.file, version: file.version }
      this.diskFileOfConflict = null
      if (this.currentStatus.kind === 'conflict') this.currentStatus = { kind: 'clean' }
      this.settle()
      return { kind: 'none' }
    }
    if (this.currentStatus.kind === 'clean' && !this.hasUnsavedChanges) return { kind: 'reload', file }
    this.conflictFound({ disk: file })
    return { kind: 'none' }
  }

  /** The stamp the disk is known to have: the conflict's disk version, else the buffer's version. */
  private knownDiskStamp(): FileStamp | null {
    if (this.isMissingOnDisk) return null
    if (this.currentStatus.kind === 'conflict') return this.currentStatus.diskVersion === 'deleted' ? null : this.currentStatus.diskVersion
    return this.version
  }

  private isStillAt({ versionAtSend }: { readonly versionAtSend: FileVersion }): boolean {
    const { mtimeNs, sizeBytes, sha256 } = this.version
    return versionAtSend.mtimeNs === mtimeNs && versionAtSend.sizeBytes === sizeBytes && versionAtSend.sha256 === sha256
  }

  /** Puts a clean, dirty or failed document in the state its content says. Returns whether the status changed. */
  private settle(): boolean {
    const before: DocumentStatus['kind'] = this.currentStatus.kind
    this.currentStatus = this.hasUnsavedChanges ? { kind: 'dirty' } : { kind: 'clean' }
    return before !== this.currentStatus.kind
  }
}
