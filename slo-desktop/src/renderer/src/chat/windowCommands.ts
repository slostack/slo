/**
 * Window commands (113.a.2.6 §6.1): slash lines the desktop window runs by itself. They never
 * reach the session. Every other line that starts with `/` is a session command and travels as a prompt.
 */

export type WindowCommandAction =
  | { readonly kind: 'clear-chat' }
  | { readonly kind: 'new-session' }
  | { readonly kind: 'stop-session' }
  | { readonly kind: 'open-authentication' }
  | { readonly kind: 'notice'; readonly message: string }

export type CommandLineInterpretation =
  | { readonly kind: 'prompt' }
  | { readonly kind: 'session-command' }
  | { readonly kind: 'window-command'; readonly action: WindowCommandAction }

export interface InterpretCommandLineInput {
  /** The submitted draft, already trimmed by the composer. */
  readonly text: string
}

const STOP_SESSION: WindowCommandAction = { kind: 'stop-session' }

/** The one table of window commands, keyed by the lower-case name after the slash. */
export const WINDOW_COMMANDS: Readonly<Record<string, WindowCommandAction>> = {
  clear: { kind: 'clear-chat' },
  new: { kind: 'new-session' },
  exit: STOP_SESSION,
  quit: STOP_SESSION,
  q: STOP_SESSION,
  theme: { kind: 'notice', message: 'The desktop follows the system theme.' },
  auth: { kind: 'open-authentication' }
}

/** Decides who runs a submitted line: nobody special (prompt), the session, or this window. */
export function interpretCommandLine({ text }: InterpretCommandLineInput): CommandLineInterpretation {
  if (!text.startsWith('/')) return { kind: 'prompt' }
  const commandName: string = text.slice(1).split(/\s/, 1)[0].toLowerCase()
  const action: WindowCommandAction | undefined = Object.hasOwn(WINDOW_COMMANDS, commandName)
    ? WINDOW_COMMANDS[commandName]
    : undefined
  return action === undefined ? { kind: 'session-command' } : { kind: 'window-command', action }
}
