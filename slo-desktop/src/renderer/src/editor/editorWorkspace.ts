import type {
  FileVersion,
  ReadOnlyReason,
  WorkspaceDirectoryListing,
  WorkspaceFile,
  WorkspaceFileIndex
} from '../../../shared/contract'
import type { CodeEditorEngine } from './codeEditorEngine'
import { describeOpenFailure, type OpenInEditorOutcome } from './editorIntent'
import type { FileListing, FileSource } from './fileSource'
import { languageNameOf } from './languageName'

/** How long the quick-open index is reused before it is asked for again (114 §6.5.4). */
export const FILE_INDEX_CACHE_MS: number = 30_000

/** One open file. In 114.a.4 every document is clean and shown read-only; 114.a.5 adds the edit states. */
export interface OpenDocument {
  /** Workspace key + ':' + normalised path, so two spellings of one file are one document. */
  readonly documentId: string
  /** Normalised, relative, posix, as the helper returned it. */
  readonly path: string
  readonly version: FileVersion
  /** What the helper and main allow. 114.a.4 still shows every document read-only. */
  readonly isEditable: boolean
  readonly readOnlyReason: ReadOnlyReason | null
}

export interface EditorWorkspaceOptions {
  /** `nodeId + ':' + projectPath` of the worktree (D9). */
  readonly key: string
  readonly files: FileSource
  readonly listing: FileListing
  readonly engine: CodeEditorEngine
  /** The node's label, for the "too old" notice. */
  readonly nodeLabel: string
  /** Milliseconds clock for the index cache. */
  readonly now?: () => number
}

/**
 * The open files of one worktree: which are open, which is active, and the explorer and quick-open caches.
 *
 * WHAT: Opens files through its `FileSource`, tells the engine to create, show and close their views, and turns
 * failures into the outcomes the user sees.
 * WHO: `EditorController` holds one per worktree and shows the one of the viewed session.
 * WHEN: For the window's lifetime; documents stay open while another worktree is shown.
 */
export class EditorWorkspace {
  readonly key: string
  private readonly files: FileSource
  private readonly listing: FileListing
  private readonly engine: CodeEditorEngine
  private readonly nodeLabel: string
  private readonly now: () => number
  /** Insertion order is tab order. */
  private readonly openDocuments: Map<string, OpenDocument> = new Map()
  /** Each spelling the user typed, mapped to the document it named, so a reopen needs no read. */
  private readonly documentIdBySpelling: Map<string, string> = new Map()
  private activeId: string | null = null
  private readonly directoryListings: Map<string, Promise<WorkspaceDirectoryListing>> = new Map()
  private fileIndex: { readonly loadedAtMs: number; readonly index: Promise<WorkspaceFileIndex> } | null = null

  constructor({ key, files, listing, engine, nodeLabel, now = (): number => Date.now() }: EditorWorkspaceOptions) {
    this.key = key
    this.files = files
    this.listing = listing
    this.engine = engine
    this.nodeLabel = nodeLabel
    this.now = now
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

  /** Closes a tab; the next tab (or the previous one) becomes active. Closing an unknown tab does nothing. */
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
    this.openDocuments.set(documentId, {
      documentId,
      path: file.path,
      version: file.version,
      isEditable: file.isEditable,
      readOnlyReason: file.readOnlyReason
    })
    // 114.a.4 ships without writing: every view is read-only until 114.a.5 lifts it for editable files.
    this.engine.openDocument({ documentId, text: file.text, languageName: languageNameOf({ path: file.path }), isReadOnly: true })
  }

  private focus({ documentId, line }: { readonly documentId: string; readonly line?: number }): OpenInEditorOutcome {
    this.activate({ documentId })
    if (line !== undefined) this.engine.revealLine({ documentId, line })
    return { kind: 'opened' }
  }
}
