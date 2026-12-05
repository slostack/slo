import type { DiffDocument } from './diffDocument'

/**
 * Diff view state (114 §4.4): what the user chose on a diff card, by diff key. The chat rebuilds its column on every
 * change, so a card's choices live here and the card is drawn from them again (see `DiffCardController.restore`).
 *
 * The layout a new diff opens with is a global default kept in `localStorage['slo.diff.layout']` (D6). A switch on
 * any diff makes its layout the default at once (114.b.D). A diff's own layout is pinned the first time it is seen,
 * so a switch redraws only the switched card: diffs already drawn keep theirs, diffs drawn later open in the new one.
 */

export type DiffLayout = 'unified' | 'split'

/** Every layout, in the order the file header offers them. */
export const DIFF_LAYOUTS: readonly DiffLayout[] = ['unified', 'split']

export interface DiffViewState {
  /** The layout the diff opened in: the default when it was first seen. Files without their own choice show it. */
  readonly layout: DiffLayout
  /** Layout the user chose per file (by file index as text). A file not listed shows {@link DiffViewState.layout}. */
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

/** A diff's state before the user touched it: the given layout; tool rows start folded, fences never fold. */
export function defaultDiffViewState({ document, layout }: { readonly document: DiffDocument; readonly layout: DiffLayout }): DiffViewState {
  return {
    layout,
    layoutByFileKey: new Map<string, DiffLayout>(),
    expandedRegionKeys: new Set<string>(),
    collapsedFileKeys: new Set<string>(),
    isFoldedAtLineLimit: document.origin === 'tool_edit' || document.origin === 'tool_write'
  }
}

/** The view states of every diff card in the window, least recently used dropped first. */
export class DiffViewStateStore {
  private readonly storage: DiffLayoutStorage | null
  private readonly stateByDiffKey: Map<string, DiffViewState> = new Map<string, DiffViewState>()
  /** The layout diffs first seen from now on open in. Read from storage at start; every switch replaces it. */
  private currentDefaultLayout: DiffLayout

  constructor({ storage = windowStorage() }: DiffViewStateStoreOptions = {}) {
    this.storage = storage
    this.currentDefaultLayout = readLayout({ storage })
  }

  /** The layout a diff first seen now opens in. */
  get defaultLayout(): DiffLayout {
    return this.currentDefaultLayout
  }

  /** The state of a diff: what the user chose, else its default, which is kept from now on (pins its layout). */
  stateFor({ diffKey, document }: { readonly diffKey: string; readonly document: DiffDocument }): DiffViewState {
    const state: DiffViewState = this.stateByDiffKey.get(diffKey) ?? defaultDiffViewState({ document, layout: this.currentDefaultLayout })
    this.save({ diffKey, state })
    return state
  }

  /** Show one file in a layout, and make that layout the default now and after the next start. */
  setFileLayout({ diffKey, document, fileKey, layout }: DiffStateChange & { readonly fileKey: string; readonly layout: DiffLayout }): void {
    const state: DiffViewState = this.stateFor({ diffKey, document })
    this.save({ diffKey, state: { ...state, layoutByFileKey: new Map([...state.layoutByFileKey, [fileKey, layout]]) } })
    this.currentDefaultLayout = layout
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
