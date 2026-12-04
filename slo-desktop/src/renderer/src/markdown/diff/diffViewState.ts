import type { DiffDocument } from './diffDocument'

/**
 * Diff view state (114 §4.4): what the user chose on a diff card, by diff key. The chat rebuilds its column on every
 * change, so a card's choices live here and the card is drawn from them again (see `DiffCardController.restore`).
 * The layout a new diff opens with is a global default kept in `localStorage['slo.diff.layout']` (D6).
 */

export type DiffLayout = 'unified' | 'split'

export interface DiffViewState {
  /** Layout the user chose per file (by file index as text). A file not listed uses the store's default layout. */
  readonly layoutByFileKey: ReadonlyMap<string, DiffLayout>
  /** Folded runs the user expanded, as `<file index>:<region index>`. */
  readonly expandedRegionKeys: ReadonlySet<string>
  /** Files the user collapsed, by file index as text. */
  readonly collapsedFileKeys: ReadonlySet<string>
  /** True while a tool row's diff shows only its first {@link TOOL_ROW_FOLD_LINES} lines. */
  readonly isFoldedAtLineLimit: boolean
}

/** A tool row's diff folds after this many lines, with a "Show all N lines" button (114 §4.4). */
export const TOOL_ROW_FOLD_LINES: number = 40

/** The storage key of the global default layout. */
export const DIFF_LAYOUT_STORAGE_KEY: string = 'slo.diff.layout'

/** Where the default layout is kept. `window.localStorage` in the app; absent or throwing storage means unified. */
export interface DiffLayoutStorage {
  getItem(key: string): string | null
  setItem(key: string, value: string): void
}

export interface DiffViewStateStoreOptions {
  /** Defaults to `window.localStorage` when it can be read. */
  readonly storage?: DiffLayoutStorage | null
}

const STORE_CAPACITY: number = 500

/** A diff's state before the user touched it. Tool rows start folded; fences never fold. */
export function defaultDiffViewState({ document }: { readonly document: DiffDocument }): DiffViewState {
  return {
    layoutByFileKey: new Map<string, DiffLayout>(),
    expandedRegionKeys: new Set<string>(),
    collapsedFileKeys: new Set<string>(),
    isFoldedAtLineLimit: document.origin === 'tool_edit' || document.origin === 'tool_write'
  }
}

/** The view states of every diff card in the window, least recently used dropped first. */
export class DiffViewStateStore {
  /** The layout files open with unless the user chose another. Read once, when the store is built. */
  readonly defaultLayout: DiffLayout
  private readonly storage: DiffLayoutStorage | null
  private readonly stateByDiffKey: Map<string, DiffViewState> = new Map<string, DiffViewState>()

  constructor({ storage = windowStorage() }: DiffViewStateStoreOptions = {}) {
    this.storage = storage
    this.defaultLayout = readLayout({ storage })
  }

  /** The state of a diff: what the user chose, else its default. */
  stateFor({ diffKey, document }: { readonly diffKey: string; readonly document: DiffDocument }): DiffViewState {
    const state: DiffViewState | undefined = this.stateByDiffKey.get(diffKey)
    if (state === undefined) return defaultDiffViewState({ document })
    this.save({ diffKey, state })
    return state
  }

  /** The layout one file shows. */
  layoutOf({ state, fileKey }: { readonly state: DiffViewState; readonly fileKey: string }): DiffLayout {
    return state.layoutByFileKey.get(fileKey) ?? this.defaultLayout
  }

  /** Show one file in a layout, and make that layout the default for diffs opened after the next start. */
  setFileLayout({ diffKey, document, fileKey, layout }: DiffStateChange & { readonly fileKey: string; readonly layout: DiffLayout }): void {
    const state: DiffViewState = this.stateFor({ diffKey, document })
    this.save({ diffKey, state: { ...state, layoutByFileKey: new Map([...state.layoutByFileKey, [fileKey, layout]]) } })
    writeLayout({ storage: this.storage, layout })
  }

  /** Expand a folded run, or fold it again. */
  toggleRegion({ diffKey, document, regionKey }: DiffStateChange & { readonly regionKey: string }): void {
    const state: DiffViewState = this.stateFor({ diffKey, document })
    this.save({ diffKey, state: { ...state, expandedRegionKeys: toggled({ keys: state.expandedRegionKeys, key: regionKey }) } })
  }

  /** Collapse a file to its header, or open it again. */
  toggleFile({ diffKey, document, fileKey }: DiffStateChange & { readonly fileKey: string }): void {
    const state: DiffViewState = this.stateFor({ diffKey, document })
    this.save({ diffKey, state: { ...state, collapsedFileKeys: toggled({ keys: state.collapsedFileKeys, key: fileKey }) } })
  }

  /** Unfold a tool row's diff past its first lines. */
  showAllLines({ diffKey, document }: DiffStateChange): void {
    this.save({ diffKey, state: { ...this.stateFor({ diffKey, document }), isFoldedAtLineLimit: false } })
  }

  private save({ diffKey, state }: { readonly diffKey: string; readonly state: DiffViewState }): void {
    this.stateByDiffKey.delete(diffKey)
    this.stateByDiffKey.set(diffKey, state)
    const oldestKey: string | undefined = this.stateByDiffKey.size > STORE_CAPACITY ? this.stateByDiffKey.keys().next().value : undefined
    if (oldestKey !== undefined) this.stateByDiffKey.delete(oldestKey)
  }
}

interface DiffStateChange {
  readonly diffKey: string
  /** The diff's document, for its default state when the user has not touched it yet. */
  readonly document: DiffDocument
}

function toggled({ keys, key }: { readonly keys: ReadonlySet<string>; readonly key: string }): ReadonlySet<string> {
  const next: Set<string> = new Set<string>(keys)
  if (!next.delete(key)) next.add(key)
  return next
}

/** Storage can be missing or throw (a sandboxed or private page); the layout then simply is not remembered. */
function windowStorage(): DiffLayoutStorage | null {
  try {
    return typeof window === 'undefined' ? null : window.localStorage
  } catch {
    return null
  }
}

function readLayout({ storage }: { readonly storage: DiffLayoutStorage | null }): DiffLayout {
  try {
    return storage?.getItem(DIFF_LAYOUT_STORAGE_KEY) === 'split' ? 'split' : 'unified'
  } catch {
    return 'unified'
  }
}

function writeLayout({ storage, layout }: { readonly storage: DiffLayoutStorage | null; readonly layout: DiffLayout }): void {
  try {
    storage?.setItem(DIFF_LAYOUT_STORAGE_KEY, layout)
  } catch {
    // A full or blocked storage only loses the default for the next start.
  }
}
