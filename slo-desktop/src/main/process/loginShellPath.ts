/**
 * Reads PATH from the user's login shell. A packaged app opened from Finder or the Dock inherits launchd's
 * minimal PATH, which does not hold `~/.local/bin` (where pipx installs `slo`) or Homebrew, so the local
 * helper would not start. The shell's own profile is the one place that knows where the user put `slo`.
 */
import { execFile } from 'node:child_process'

/** Marks the PATH in the shell's output, so banners printed by profile scripts are ignored. */
const PATH_MARKER = '__SLO_LOGIN_SHELL_PATH__'

/** `\${PATH}` is braced so the shell does not read `$PATH__SLO_…` as one variable name. */
const PRINT_PATH_COMMAND = `printf '%s' "${PATH_MARKER}\${PATH}${PATH_MARKER}"`

export interface LoginShellPathOptions {
  /** The user's shell, for example `/bin/zsh`. */
  readonly shell: string
  /** Time the shell has to print PATH before it is killed and the lookup fails. */
  readonly timeoutMs: number
  /** The environment the shell starts with. Defaults to this process's environment. */
  readonly env?: NodeJS.ProcessEnv
}

/**
 * Runs `<shell> -ilc` and returns the PATH it prints. Returns null when the shell is missing, fails, hangs past
 * `timeoutMs` or prints no PATH; the caller then keeps the PATH it has.
 */
export function loginShellPath({ shell, timeoutMs, env = process.env }: LoginShellPathOptions): Promise<string | null> {
  return new Promise((resolve) => {
    execFile(shell, ['-ilc', PRINT_PATH_COMMAND], { env, timeout: timeoutMs, encoding: 'utf8' }, (error, stdout) => {
      resolve(error === null ? markedPath(stdout) : null)
    })
  })
}

function markedPath(output: string): string | null {
  const [, path] = output.split(PATH_MARKER)
  return path === undefined || path === '' ? null : path
}
