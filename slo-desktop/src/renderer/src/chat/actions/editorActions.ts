import type { EditorOpenMode, OpenInEditor, OpenInEditorOutcome, OpenInEditorRequest } from '../../editor/editorIntent'
import type { ChatActionContext, ChatActionRegistry } from '../chatActionRegistry'
import type { EditContextBook } from '../editContextBook'

/**
 * The chat's editor actions (114.a.6 §2.5, §6.7). Snippet headers, diff file headers, tool rows and file links all
 * carry `data-action="open-in-editor" data-path data-line? data-mode`; one handler turns them into one
 * {@link OpenInEditor} request. The app binds the viewed session, so no button names a session. `show-edit-context`
 * reads an `edit` row's file once to give its diff whole-file context.
 */

/** What the chat needs from the editor. `EditorWiring` provides it; the chat never calls a bridge. */
export interface ChatEditor {
  readonly openInEditor: OpenInEditor
  /** Shows one short line to the user (the app's notice). */
  readonly showNotice: (input: { readonly message: string }) => void
  /** The text of a file of the viewed worktree as it is on disk now. Rejects when it cannot be read. */
  readonly readFileText: (input: { readonly path: string }) => Promise<string>
}

export interface RegisterEditorActionsOptions {
  readonly registry: ChatActionRegistry
  readonly editor: ChatEditor
  readonly editContexts: EditContextBook
  /** An edit row's context arrived: the chat redraws so the row shows it. */
  readonly onEditContextChanged: () => void
}

/** A Map, so an attribute such as `constructor` is not a hit. */
const MODE_BY_ATTRIBUTE: ReadonlyMap<string, EditorOpenMode> = new Map<string, EditorOpenMode>([
  ['file', 'file'],
  ['diff', 'diff']
])

/** Register the editor actions on the chat's registry. */
export function registerEditorActions({ registry, editor, editContexts, onEditContextChanged }: RegisterEditorActionsOptions): void {
  registry.register({
    action: 'open-in-editor',
    handler: async ({ trigger, event }: ChatActionContext): Promise<void> => {
      // A tool row's Open sits in its <summary>, where a click would also fold the row.
      event.preventDefault()
      const request: OpenInEditorRequest | null = requestOf({ trigger })
      if (request === null) return
      const notice: string | null = noticeOf({ outcome: await editor.openInEditor(request) })
      if (notice !== null) editor.showNotice({ message: notice })
    }
  })
  registry.register({
    action: 'show-edit-context',
    handler: async ({ trigger, event }: ChatActionContext): Promise<void> => {
      event.preventDefault()
      const key: string | undefined = trigger.dataset.editKey
      if (key !== undefined && (await editContexts.load({ key, readFileText: editor.readFileText }))) onEditContextChanged()
    }
  })
}

/** The request a button names; null for a button without a path or with an unknown mode. */
function requestOf({ trigger }: { readonly trigger: HTMLElement }): OpenInEditorRequest | null {
  const { path, line, mode } = trigger.dataset
  const openMode: EditorOpenMode | undefined = mode === undefined ? undefined : MODE_BY_ATTRIBUTE.get(mode)
  if (path === undefined || path === '' || openMode === undefined) return null
  const lineNumber: number = Number(line)
  return Number.isInteger(lineNumber) && lineNumber > 0 ? { path, line: lineNumber, mode: openMode } : { path, mode: openMode }
}

/** A refusal's message, or the note of a diff that fell back to the file; nothing for a plain success. */
function noticeOf({ outcome }: { readonly outcome: OpenInEditorOutcome }): string | null {
  return outcome.kind === 'opened' ? (outcome.note ?? null) : outcome.message
}
