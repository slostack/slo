import type { ToolFileChange } from '../../../shared/contract'
import { locateEditsInFile, type LocatedEdit } from '../markdown/diff/locateEdits'

/**
 * The whole-file context of `edit` rows (114.a.6 §6.7, S6-6). An edit row shows its fragment diff and a "Show
 * context" button; the file is read only when the user presses it, never automatically. When every replacement is
 * found once in the file as it is now, the row then shows the whole-file diff; otherwise it says context is not
 * available.
 *
 * The tool-row section tells the book which change each row shows ({@link track}); the chat action asks it to
 * {@link load}; the section reads the result on the next render. One book per window, like the diff registry, so a
 * context survives chat rebuilds and tab switches.
 */

export type EditContext = ({ readonly kind: 'located' } & LocatedEdit) | { readonly kind: 'unavailable' }

type EditChange = Extract<ToolFileChange, { readonly operation: 'edit' }>

/** Rows remembered at once; the least recently tracked is forgotten first. A forgotten row shows its button again. */
const EDIT_CONTEXT_LIMIT: number = 200

export class EditContextBook {
  private readonly changeByKey: Map<string, EditChange> = new Map()
  private readonly contextByKey: Map<string, EditContext> = new Map()

  /** A row with this key shows this edit. Called while rendering; cheap and idempotent. */
  track({ key, change }: { readonly key: string; readonly change: EditChange }): void {
    this.changeByKey.delete(key)
    this.changeByKey.set(key, change)
    if (this.changeByKey.size <= EDIT_CONTEXT_LIMIT) return
    const oldest: string | undefined = this.changeByKey.keys().next().value
    if (oldest === undefined) return
    this.changeByKey.delete(oldest)
    this.contextByKey.delete(oldest)
  }

  /** The context loaded for a row, or null while none was asked for. */
  contextOf({ key }: { readonly key: string }): EditContext | null {
    return this.contextByKey.get(key) ?? null
  }

  /**
   * Reads the row's file once and locates its edit. Never rejects: a failed read, like a file that changed since the
   * edit, makes the context unavailable.
   *
   * @returns {Promise<boolean>} Whether the row's context changed, so the caller redraws only then.
   */
  async load({ key, readFileText }: { readonly key: string; readonly readFileText: (input: { readonly path: string }) => Promise<string> }): Promise<boolean> {
    const change: EditChange | undefined = this.changeByKey.get(key)
    if (change === undefined) return false
    const currentText: string | null = await readFileText({ path: change.path }).catch((): null => null)
    const located: LocatedEdit | null = currentText === null ? null : locateEditsInFile({ currentText, edits: change.edits })
    this.contextByKey.set(key, located === null ? { kind: 'unavailable' } : { kind: 'located', ...located })
    return true
  }
}

/** The window's edit contexts. */
export const chatEditContexts: EditContextBook = new EditContextBook()
