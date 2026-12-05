import type { WorkingTreeChange, WorkspaceChangedFile, WorkspaceDirectoryListing, WorkspaceEntry } from '../../../shared/contract'
import { buildElement } from '../dom/buildElement'
import { changeMarkerOf, type ChangeMarker } from './changeMarker'

const TRUNCATED_NOTE: string = 'Showing the first 2,000 entries.'
const REVEALED_CLASS: string = 'file-explorer__row--revealed'
const CHANGED_CLASS: string = 'file-explorer__row--changed'

export interface FileExplorerOptions {
  /** One folder of the worktree; '' is the root. The helper hides `.git` and gitignored entries. */
  readonly listDirectory: (input: { readonly directory: string }) => Promise<WorkspaceDirectoryListing>
  readonly onOpenFile: (input: { readonly path: string }) => void
  /** The Refresh button: the owner forgets its cached listings before the explorer lists again. */
  readonly onRefresh: () => void
}

/** A folder the explorer has listed, and whether its children show. */
interface FolderState {
  readonly listing: WorkspaceDirectoryListing
  isExpanded: boolean
}

/**
 * The worktree tree (114 §6.5.4). Folders load lazily: each is listed the first time it is expanded and kept
 * until Refresh. Rows are buttons with `data-path`, so the whole tree works from the keyboard. 114.b.E: a file that
 * differs from HEAD carries its change letter (`M`, `A`, `U`) and `data-change`.
 */
export class FileExplorer {
  readonly element: HTMLElement
  private readonly options: FileExplorerOptions
  private readonly treeElement: HTMLElement = buildElement({ tagName: 'div', className: 'file-explorer__tree', attributes: { role: 'tree' } })
  private readonly folders: Map<string, FolderState> = new Map()
  private revealedPath: string | null = null
  /** 114.b.E: the change of each file that differs from HEAD, by path; drawn as row markers. */
  private changeByPath: ReadonlyMap<string, WorkingTreeChange> = new Map()
  /** The changes drawn last, so a redraw of the same answer is skipped. */
  private shownChanges: readonly WorkspaceChangedFile[] = []

  constructor(options: FileExplorerOptions) {
    this.options = options
    const refreshButton: HTMLButtonElement = buildElement({
      tagName: 'button',
      className: 'file-explorer__refresh',
      text: 'Refresh',
      attributes: { type: 'button', title: 'List the folders again' }
    })
    refreshButton.addEventListener('click', (): void => void this.refresh())
    this.element = buildElement({
      tagName: 'nav',
      className: 'file-explorer',
      attributes: { 'aria-label': 'Files' },
      children: [buildElement({ tagName: 'div', className: 'file-explorer__head', children: [buildElement({ tagName: 'span', text: 'Files' }), refreshButton] }), this.treeElement]
    })
    this.treeElement.addEventListener('click', (event: MouseEvent): void => this.handleRowClick({ event }))
  }

  /** Lists the root and draws it. Safe to call again; a listed root is not asked for twice. */
  async load(): Promise<void> {
    await this.ensureListed({ directory: '' })
    this.draw()
  }

  /** Expands a folder (listing it the first time) or collapses it. */
  async toggle({ path }: { readonly path: string }): Promise<void> {
    const folder: FolderState | undefined = this.folders.get(path)
    if (folder !== undefined && folder.isExpanded) {
      folder.isExpanded = false
    } else {
      ;(await this.ensureListed({ directory: path })).isExpanded = true
    }
    this.draw()
  }

  /** Expands every folder from the root down to `path` and marks it (`/code` given a folder). */
  async revealDirectory({ path }: { readonly path: string }): Promise<void> {
    const parts: string[] = path.split('/').filter((part: string) => part !== '' && part !== '.')
    for (let depth: number = 1; depth <= parts.length; depth += 1) {
      ;(await this.ensureListed({ directory: parts.slice(0, depth).join('/') })).isExpanded = true
    }
    this.revealedPath = parts.join('/')
    this.draw()
  }

  // 114.b.E
  /** Marks the files that differ from HEAD; a repeat of the changes shown last changes nothing. */
  showChanges({ changes }: { readonly changes: readonly WorkspaceChangedFile[] }): void {
    if (changes === this.shownChanges) return
    this.shownChanges = changes
    this.changeByPath = new Map(changes.map((changedFile: WorkspaceChangedFile) => [changedFile.path, changedFile.change]))
    this.draw()
  }

  private async refresh(): Promise<void> {
    const expanded: string[] = [...this.folders].filter(([, folder]: [string, FolderState]) => folder.isExpanded).map(([path]: [string, FolderState]) => path)
    this.options.onRefresh()
    this.folders.clear()
    await this.ensureListed({ directory: '' })
    for (const path of expanded) {
      await this.ensureListed({ directory: path }).then((folder: FolderState): void => {
        folder.isExpanded = true
      }, (): void => undefined)
    }
    this.draw()
  }

  private async ensureListed({ directory }: { readonly directory: string }): Promise<FolderState> {
    const known: FolderState | undefined = this.folders.get(directory)
    if (known !== undefined) return known
    const folder: FolderState = { listing: await this.options.listDirectory({ directory }), isExpanded: directory === '' }
    this.folders.set(directory, folder)
    return folder
  }

  private handleRowClick({ event }: { readonly event: MouseEvent }): void {
    const row: HTMLElement | null = event.target instanceof Element ? event.target.closest<HTMLElement>('[data-path]') : null
    if (row === null) return
    const path: string = row.dataset.path ?? ''
    if (row.dataset.kind === 'directory') void this.toggle({ path })
    else this.options.onOpenFile({ path })
  }

  private draw(): void {
    const root: FolderState | undefined = this.folders.get('')
    this.treeElement.replaceChildren(...(root === undefined ? [] : this.buildRows({ folder: root, depth: 0 })))
  }

  private buildRows({ folder, depth }: { readonly folder: FolderState; readonly depth: number }): HTMLElement[] {
    const rows: HTMLElement[] = []
    for (const entry of folder.listing.entries) {
      rows.push(this.buildRow({ entry, depth }))
      const child: FolderState | undefined = this.folders.get(entry.path)
      if (entry.kind === 'directory' && child?.isExpanded === true) rows.push(...this.buildRows({ folder: child, depth: depth + 1 }))
    }
    if (folder.listing.truncated) rows.push(buildElement({ tagName: 'div', className: 'file-explorer__note', text: TRUNCATED_NOTE }))
    return rows
  }

  private buildRow({ entry, depth }: { readonly entry: WorkspaceEntry; readonly depth: number }): HTMLElement {
    const isExpanded: boolean = this.folders.get(entry.path)?.isExpanded === true
    const change: WorkingTreeChange | undefined = entry.kind === 'file' ? this.changeByPath.get(entry.path) : undefined
    const marker: ChangeMarker | null = change === undefined ? null : changeMarkerOf({ change })
    const classes: string[] = ['file-explorer__row', `file-explorer__row--${entry.kind}`]
    if (entry.path === this.revealedPath) classes.push(REVEALED_CLASS)
    if (marker !== null) classes.push(CHANGED_CLASS)
    const row: HTMLButtonElement = buildElement({
      tagName: 'button',
      className: classes.join(' '),
      attributes: {
        type: 'button',
        role: 'treeitem',
        title: marker === null ? entry.path : `${entry.path} — ${marker.label}`,
        'data-path': entry.path,
        'data-kind': entry.kind,
        ...(change === undefined ? {} : { 'data-change': change })
      },
      children: [
        entry.kind === 'directory' ? `${isExpanded ? '▾' : '▸'} ${entry.name}` : entry.name,
        ...(marker === null ? [] : [buildElement({ tagName: 'span', className: 'file-explorer__marker', text: marker.letter, attributes: { 'aria-hidden': 'true' } })])
      ]
    })
    // Indentation goes through CSSOM: the CSP allows inline styles for Monaco alone (D17), not for our markup.
    row.style.setProperty('--depth', String(depth))
    return row
  }
}
