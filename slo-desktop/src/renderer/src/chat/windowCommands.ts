/**
 * Window commands (113.a.2.6 §6.1): slash lines the desktop window runs by itself. They never
 * reach the session. Every other line that starts with `/` is a session command and travels as a prompt.
 *
 * `/code` (114.a.4 §6.5.5) is window-handled too: in a session host it would trigger the TUI's `code_path`
 * intent and try to launch nvim on the host machine (D10).
 */
import type { OpenInEditorRequest } from '../editor/editorIntent'

export type WindowCommandAction =
  | { readonly kind: 'clear-chat' }
  | { readonly kind: 'new-session' }
  | { readonly kind: 'stop-session' }
  | { readonly kind: 'open-authentication' }
  | { readonly kind: 'notice'; readonly message: string }
  | { readonly kind: 'open-editor'; readonly request: OpenInEditorRequest }

export type CommandLineInterpretation =
  | { readonly kind: 'prompt' }
  | { readonly kind: 'session-command' }
  | { readonly kind: 'window-command'; readonly action: WindowCommandAction }

export interface InterpretCommandLineInput {
  /** The submitted draft, already trimmed by the composer. */
  readonly text: string
}

/** A table entry: a fixed action, or one built from the text after the command name. */
export type WindowCommandEntry = WindowCommandAction | ((input: { readonly argument: string }) => WindowCommandAction)

const STOP_SESSION: WindowCommandAction = { kind: 'stop-session' }
const CODE_USAGE: string = 'Usage: /code <path>[:line] (quote paths containing spaces).'
/** A trailing `:<line>` or `:<line>:<column>`. Anything else after a colon is part of the path (`a:b.ts`). */
const LINE_SUFFIX_PATTERN: RegExp = /^(.*?):(\d+)(?::\d+)?$/

/** The one table of window commands, keyed by the lower-case name after the slash. */
export const WINDOW_COMMANDS: Readonly<Record<string, WindowCommandEntry>> = {
  clear: { kind: 'clear-chat' },
  new: { kind: 'new-session' },
  exit: STOP_SESSION,
  quit: STOP_SESSION,
  q: STOP_SESSION,
  theme: { kind: 'notice', message: 'The desktop follows the system theme.' },
  auth: { kind: 'open-authentication' },
  code: ({ argument }: { readonly argument: string }): WindowCommandAction => parseCodeArgument({ argument })
}

/** Decides who runs a submitted line: nobody special (prompt), the session, or this window. */
export function interpretCommandLine({ text }: InterpretCommandLineInput): CommandLineInterpretation {
  if (!text.startsWith('/')) return { kind: 'prompt' }
  const commandName: string = text.slice(1).split(/\s/, 1)[0].toLowerCase()
  if (!Object.hasOwn(WINDOW_COMMANDS, commandName)) return { kind: 'session-command' }
  const entry: WindowCommandEntry = WINDOW_COMMANDS[commandName]
  const argument: string = text.slice(1 + commandName.length).trim()
  return { kind: 'window-command', action: typeof entry === 'function' ? entry({ argument }) : entry }
}

/**
 * Reads the argument of `/code`: one path token, shell-quoted when it holds spaces (the TUI's one-token rule),
 * with an optional `:line` or `:line:column` suffix. Line 0 opens at the top; the column is ignored.
 *
 * @param {{ argument: string }} options - The text after `/code`.
 * @returns The editor request, or the usage notice for an empty, multi-token or unbalanced argument.
 */
export function parseCodeArgument({
  argument
}: {
  readonly argument: string
}): { readonly kind: 'open-editor'; readonly request: OpenInEditorRequest } | { readonly kind: 'notice'; readonly message: string } {
  const tokens: string[] | null = splitShellWords({ text: argument })
  if (tokens === null || tokens.length !== 1) return { kind: 'notice', message: CODE_USAGE }
  const suffix: RegExpMatchArray | null = tokens[0].match(LINE_SUFFIX_PATTERN)
  const path: string = suffix === null ? tokens[0] : suffix[1]
  const line: number = suffix === null ? 0 : Number(suffix[2])
  if (path === '') return { kind: 'notice', message: CODE_USAGE }
  return { kind: 'open-editor', request: line > 0 ? { path, line, mode: 'file' } : { path, mode: 'file' } }
}

/**
 * Splits text into words like a POSIX shell, decoding quotes but never evaluating anything: single quotes keep
 * everything, double quotes and bare text honour backslash escapes, and adjacent pieces join (`"a b":1` → `a b:1`).
 *
 * @returns {string[] | null} The words, or null for an unbalanced quote.
 */
function splitShellWords({ text }: { readonly text: string }): string[] | null {
  const words: string[] = []
  let word: string | null = null
  let quote: '"' | "'" | null = null
  for (let index: number = 0; index < text.length; index += 1) {
    const character: string = text[index]
    if (quote === "'") {
      if (character === "'") quote = null
      else word += character
    } else if (character === '\\' && index + 1 < text.length) {
      index += 1
      word = (word ?? '') + text[index]
    } else if (quote === '"') {
      if (character === '"') quote = null
      else word += character
    } else if (character === '"' || character === "'") {
      quote = character
      word = word ?? ''
    } else if (/\s/.test(character)) {
      if (word !== null) words.push(word)
      word = null
    } else {
      word = (word ?? '') + character
    }
  }
  if (quote !== null) return null
  if (word !== null) words.push(word)
  return words
}
