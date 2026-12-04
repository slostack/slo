import type { SlashCommand } from '../../../../shared/contract'

/**
 * The composer's slash autocomplete rules (114.b.P §5.2). Pure: the draft and the node's commands go in, the
 * rows to offer come out. `SlashCommandSource` loads the inputs; `SlashAutocomplete` shows the rows.
 */

/** Where the cursor is in a slash line: typing the command name, typing its argument, or not a slash line. */
export type SlashDraft =
  | { readonly kind: 'none' }
  | { readonly kind: 'command'; readonly query: string }
  | { readonly kind: 'argument'; readonly commandToken: string; readonly query: string }

/** One row the autocomplete offers. */
export interface SlashCompletionRow {
  /** What the row shows: `/tree` for a command, `markdown` for an argument. */
  readonly label: string
  /** A quieter second text: the command's description, or the command an argument belongs to. */
  readonly detail: string | null
  /** The whole draft after the row is accepted. */
  readonly replacement: string
}

/** What the autocomplete offers for one draft. */
export interface SlashCompletion {
  readonly rows: readonly SlashCompletionRow[]
  /**
   * True when the draft is already a whole command line (a command name, a bare command with an argument
   * space, or a whole choice). Enter then sends it instead of accepting the first row.
   */
  readonly isDraftComplete: boolean
}

/** No rows, nothing to accept. */
export const EMPTY_SLASH_COMPLETION: SlashCompletion = { rows: [], isDraftComplete: false }

const FIRST_WHITESPACE: RegExp = /\s/

/**
 * Read where a draft stands. Only a one-line draft that starts with `/` is a slash line.
 *
 * @param {{ draft: string }} options - The composer's text as typed.
 * @returns {SlashDraft} The command query, or the command token and argument query.
 */
export function parseSlashDraft({ draft }: { readonly draft: string }): SlashDraft {
  if (!draft.startsWith('/') || draft.includes('\n')) return { kind: 'none' }
  const line: string = draft.slice(1)
  const whitespaceIndex: number = line.search(FIRST_WHITESPACE)
  if (whitespaceIndex < 0) return { kind: 'command', query: line }
  return { kind: 'argument', commandToken: line.slice(0, whitespaceIndex), query: line.slice(whitespaceIndex).trimStart() }
}

/**
 * Find the command a token names, by its name or one of its aliases, ignoring case.
 *
 * @returns {SlashCommand | null} The command, or null when no command answers to the token.
 */
export function findSlashCommand({ token, commands }: { readonly token: string; readonly commands: readonly SlashCommand[] }): SlashCommand | null {
  const lowerToken: string = token.toLowerCase()
  return commands.find((command: SlashCommand): boolean => commandTokensOf({ command }).includes(lowerToken)) ?? null
}

export interface BuildCommandCompletionOptions {
  readonly draft: string
  /** The text after the slash. */
  readonly query: string
  /** The node's commands in display order. */
  readonly commands: readonly SlashCommand[]
}

/**
 * Offer the commands whose name or an alias starts with the query. A command named exactly comes first; the rest
 * keep display order. A command that takes an argument is offered with a trailing space, so its choices follow.
 *
 * @returns {SlashCompletion} The rows, without the one the draft already is.
 */
export function buildCommandCompletion({ draft, query, commands }: BuildCommandCompletionOptions): SlashCompletion {
  const lowerQuery: string = query.toLowerCase()
  const matching: SlashCommand[] = commands.filter((command: SlashCommand): boolean =>
    commandTokensOf({ command }).some((token: string): boolean => token.startsWith(lowerQuery))
  )
  const exact: SlashCommand | null = findSlashCommand({ token: query, commands: matching })
  const ordered: SlashCommand[] = exact === null ? matching : [exact, ...matching.filter((command: SlashCommand): boolean => command !== exact)]
  return {
    rows: withoutDraft({ draft, rows: ordered.map((command: SlashCommand): SlashCompletionRow => commandRowOf({ command })) }),
    isDraftComplete: exact !== null
  }
}

export interface BuildArgumentCompletionOptions {
  readonly draft: string
  readonly command: SlashCommand
  /** The argument typed so far, without leading spaces. */
  readonly query: string
  /** The command's whole argument strings: registry choices, then session choices. */
  readonly choices: readonly string[]
}

/**
 * Offer the choices that start with the typed argument, ignoring case. Accepting one writes the canonical command
 * name, so an alias in the draft becomes the name. An empty argument is complete: the bare command is a valid line.
 *
 * @returns {SlashCompletion} The rows, without the one the draft already is.
 */
export function buildArgumentCompletion({ draft, command, query, choices }: BuildArgumentCompletionOptions): SlashCompletion {
  const lowerQuery: string = query.toLowerCase()
  const rows: SlashCompletionRow[] = choices
    .filter((choice: string): boolean => choice.toLowerCase().startsWith(lowerQuery))
    .map((choice: string): SlashCompletionRow => ({ label: choice, detail: `/${command.name}`, replacement: `/${command.name} ${choice}` }))
  const isWholeChoice: boolean = choices.some((choice: string): boolean => choice.toLowerCase() === lowerQuery)
  return { rows: withoutDraft({ draft, rows }), isDraftComplete: query === '' || isWholeChoice }
}

/** The lower-case tokens a command answers to: its name, then its aliases. */
function commandTokensOf({ command }: { readonly command: SlashCommand }): string[] {
  return [command.name, ...command.aliases].map((token: string): string => token.toLowerCase())
}

function commandRowOf({ command }: { readonly command: SlashCommand }): SlashCompletionRow {
  const aliasNote: string = command.aliases.length === 0 ? '' : ` (${command.aliases.map((alias: string): string => `/${alias}`).join(', ')})`
  return {
    label: `/${command.name}`,
    detail: `${command.description}${aliasNote}`,
    replacement: command.argumentMode === 'none' ? `/${command.name}` : `/${command.name} `
  }
}

/** A row that would leave the draft as it is offers nothing. */
function withoutDraft({ draft, rows }: { readonly draft: string; readonly rows: readonly SlashCompletionRow[] }): SlashCompletionRow[] {
  return rows.filter((row: SlashCompletionRow): boolean => row.replacement !== draft)
}
