import { DesktopBridgeError, type DesktopErrorCode, type ReadOnlyReason } from '../../../shared/contract'

/**
 * The `openInEditor` intent (114 §2.5): one action for every "open this file" entry point. 114.a.4 wires
 * `/code`; 114.a.6 adds snippet, diff, tool-row and file-link buttons through the chat action registry
 * (`data-action="open-in-editor" data-path data-line data-mode`). The viewed session is bound by the app,
 * so components never pass a session.
 *
 * This module also owns the user-visible text of every workspace refusal and read-only reason (114.a.4 §8.8).
 */

/** Which editor view to open: the file, or (114.a.6) its HEAD ↔ working tree diff. */
export type EditorOpenMode = 'file' | 'diff'

/** What a component asks for. */
export interface OpenInEditorRequest {
  /** Worktree-relative or absolute path as the user or the agent wrote it. Never trusted; the helper confines it. */
  readonly path: string
  /** 1-based line to reveal. Absent opens at the top or the last position. */
  readonly line?: number
  readonly mode: EditorOpenMode
}

export type OpenInEditorOutcome =
  /** `note` tells the user what was shown instead of what was asked (114.a.6: a diff with no HEAD text opens the file). */
  | { readonly kind: 'opened'; readonly note?: string }
  | { readonly kind: 'refused'; readonly code: DesktopErrorCode; readonly message: string }
  | { readonly kind: 'unsupported'; readonly message: string }

/** The one entry point. Implemented by `EditorController`; handed to components as a function. */
export type OpenInEditor = (request: OpenInEditorRequest) => Promise<OpenInEditorOutcome>

const READ_ONLY_REASON_TEXT: Readonly<Record<ReadOnlyReason, string>> = {
  binary: 'Binary file.',
  over_edit_limit: 'Read-only: larger than 1 MiB.',
  truncated_at_open_limit: 'Showing the first 5 MiB.',
  not_utf8: 'Read-only: not UTF-8.'
}

/** The one-line banner and tab tooltip for a read-only file. */
export function describeReadOnlyReason({ reason }: { readonly reason: ReadOnlyReason }): string {
  return READ_ONLY_REASON_TEXT[reason]
}

/**
 * Turns a failed workspace request into the outcome the user sees.
 *
 * @param {{ error: unknown; path: string; nodeLabel: string }} options - The failure, the path as asked
 * for, and the node's label for the "too old" notice.
 * @returns {OpenInEditorOutcome} `unsupported` for an old helper, otherwise `refused` with the table's text.
 */
export function describeOpenFailure({
  error,
  path,
  nodeLabel
}: {
  readonly error: unknown
  readonly path: string
  readonly nodeLabel: string
}): OpenInEditorOutcome {
  if (!(error instanceof DesktopBridgeError)) {
    return { kind: 'refused', code: 'internal_error', message: 'The file could not be opened.' }
  }
  if (error.code === 'workspace_unsupported') {
    return { kind: 'unsupported', message: `The Slo on ${nodeLabel} is too old for the editor. Update Slo there to use it.` }
  }
  return { kind: 'refused', code: error.code, message: refusalText({ code: error.code, path, fallback: error.message }) }
}

function refusalText({ code, path, fallback }: { readonly code: DesktopErrorCode; readonly path: string; readonly fallback: string }): string {
  switch (code) {
    case 'path_outside_worktree':
      return "This path is outside the session's worktree."
    case 'path_invalid':
      return 'That path is not available.'
    case 'file_not_found':
      return `File not found: ${path}`
    case 'workspace_unavailable':
      return "This session's folder is not available."
    case 'helper_timeout':
      return 'The Slo helper did not answer in time.'
    default:
      return fallback
  }
}

// 114.a.5
/**
 * The banner text of a save that failed for a reason other than a conflict (114.a.5 §8.9).
 *
 * @param {{ error: unknown; name: string; readOnlyReason: ReadOnlyReason | null }} options - The failure, the file's
 * name, and its read-only reason when the tab has one.
 * @returns {string} One line for the banner; the buffer is kept.
 */
export function describeSaveFailure({
  error,
  name,
  readOnlyReason
}: {
  readonly error: unknown
  readonly name: string
  readonly readOnlyReason: ReadOnlyReason | null
}): string {
  const code: DesktopErrorCode | null = error instanceof DesktopBridgeError ? error.code : null
  if (code === 'file_too_large') return "This file is now larger than 1 MiB and can't be saved here."
  if (code === 'file_read_only') {
    return readOnlyReason === null ? "This file can't be saved here." : `This file can't be saved here. ${describeReadOnlyReason({ reason: readOnlyReason })}`
  }
  const message: string = code === 'helper_timeout' ? 'The Slo helper did not answer in time.' : error instanceof Error ? error.message : 'unknown error'
  return `Could not save ${name}: ${message}`
}
