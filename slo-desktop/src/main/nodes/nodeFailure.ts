/**
 * Decides why a remote node connection failed (113.a.2.9 §5.3, 113.a.2.11 §5). The functions here are pure: the
 * connection supplies the exit code, the stderr tail, the probe's stdout and whether the node was connected.
 *
 * The rules are ordered. The first rule that matches decides the kind, so the order below is the
 * order of the spec table, and a rule must not be moved above a rule it shadows.
 */
import {
  DesktopBridgeError,
  type DesktopErrorCode,
  type NodeFailure,
  type NodeFailureKind
} from '../../shared/contract'
import type { CapabilityProbeResult } from './capabilityProbe'

/** Failure kinds that the desktop retries by itself (113.a.2.9 §5.4). */
export const RETRYABLE_FAILURE_KINDS: ReadonlySet<NodeFailureKind> = new Set<NodeFailureKind>([
  'unreachable',
  'timeout',
  'connection_lost'
])

/** The fixed wording of each kind. It names what the user can do (113.a.2.9 §5.3, 113.a.2.11 §5). */
export const NODE_FAILURE_MESSAGES: Readonly<Record<NodeFailureKind, string>> = {
  auth_failed: 'SSH refused the login. Load your key into ssh-agent (ssh-add) or set an identity file, then retry.',
  host_key_rejected:
    'SSH does not trust this host key. Connect once with ssh in a terminal to check and accept it, then retry.',
  unreachable: 'Could not reach the node. Check the host, port and network.',
  slo_not_found:
    'The node has no slo command on the SSH PATH. Set the Slo command to its full path, for example ~/.local/bin/slo.',
  helper_unsupported: 'The Slo on this node does not support Slo Desktop. Update Slo on the node.',
  timeout: 'The node did not answer in time.',
  connection_lost: 'The connection to the node was lost.',
  ssh_unavailable:
    'Could not start ssh on this computer. Install OpenSSH, or set SLO_DESKTOP_SSH_PATH to the ssh executable and restart Slo Desktop.',
  helper_already_running: 'A Slo desktop helper is already running on this node.',
  helper_lock_unavailable: 'The Slo desktop helper could not take its instance lock on this node.'
}

/**
 * The failure of the local helper, shown when it stops (113.a.2.9 §5.5). It is not retried, because
 * Reconnect is the user's action for the local helper.
 */
export const LOCAL_HELPER_STOPPED_FAILURE: NodeFailure = {
  kind: 'connection_lost',
  message: 'The Slo helper stopped. Use Reconnect.',
  detail: null,
  willRetry: false
}

/** The longest `detail` in characters, the same limit as `NodeFailureSchema`. */
const DETAIL_MAX_CHARS: number = 200

/**
 * The exit code of a desktop helper that finds another desktop helper already running for this OS user
 * (113.a.2.11 §3). Not retryable: a new helper would find the same holder again.
 */
export const HELPER_ALREADY_RUNNING_EXIT_CODE: number = 75

/**
 * The exit code of a desktop helper that cannot create its instance lock (113.a.2.11 §3). Its stderr line names
 * the lock path and the reason, and becomes the failure's detail. Not retryable: the user must fix the path.
 */
export const HELPER_LOCK_UNAVAILABLE_EXIT_CODE: number = 73

/** The stdout of a capability probe that proves the Slo runs a desktop helper (113.a.2.11 §3). */
const SUPPORTED_CAPABILITY_ANSWER: string = '1'

const HOST_KEY_STDERR_PATTERN =
  /Host key verification failed|REMOTE HOST IDENTIFICATION HAS CHANGED|No \S+ host key is known/i
const AUTH_STDERR_PATTERN = /Permission denied|Too many authentication failures|No more authentication methods/i
const SLO_NOT_FOUND_STDERR_PATTERN = /command not found|not found$/im
const HELPER_UNSUPPORTED_STDERR_PATTERN = /No such command|Usage: slo/i

/** The exit code ssh uses for its own failures, such as an unreachable host. */
const SSH_OWN_FAILURE_EXIT_CODE: number = 255
const SLO_NOT_FOUND_EXIT_CODES: readonly number[] = [126, 127]
const HELPER_UNSUPPORTED_EXIT_CODE: number = 2

/** ANSI control sequences such as `\u001b[31m`, which carry colour and cursor codes. */
const ANSI_ESCAPE_SEQUENCE_PATTERN = /\u001b\[[0-?]*[ -/]*[@-~]/g

/** C0 and DEL control characters. They never reach the renderer. */
const CONTROL_CHARACTER_PATTERN = /[\u0000-\u001f\u007f]/g

/** Inputs for {@link classifyNodeExit}. */
export interface ClassifyNodeExitOptions {
  /** The child's exit code. Null when a signal ended the child or the executable did not start. */
  readonly exitCode: number | null
  /** The errno code of a failed spawn of the local ssh, such as `ENOENT`. Null when ssh started. */
  readonly spawnErrorCode: string | null
  /** The last characters of the child's stderr for the current attempt. */
  readonly stderrTail: string
  /** True when the node was `connected` when the child exited. */
  readonly wasConnected: boolean
}

/** Inputs for {@link classifyProbeError}. */
export interface ClassifyProbeErrorOptions {
  /** The error the probe request rejected with. */
  readonly error: unknown
  /** The last characters of the child's stderr for the current attempt. */
  readonly stderrTail: string
}

/** Inputs for {@link classifyCapabilityProbe}. */
export interface ClassifyCapabilityProbeOptions {
  /** What the capability probe child did. */
  readonly result: CapabilityProbeResult
  /** The last characters of the probe child's stderr. */
  readonly stderrTail: string
}

/** Inputs for {@link classifyLocalHelperExit}. */
export interface ClassifyLocalHelperExitOptions {
  /** The exit code of the local helper. Null when a signal ended it. */
  readonly exitCode: number | null
  /** The last characters of the local helper's stderr. Its last line is the detail of a helper that refused to start. */
  readonly stderrTail: string
}

/**
 * Returns the failure of a child that exited, by rules 3 to 10 of §5.3, and the exit 75 and 73 rules of 113.a.2.11 §3.
 *
 * A local ssh that did not start (rule 3) wrote no stderr, so its detail names the spawn error instead.
 * No retry is planned for it: the same executable would fail the same way until the user fixes it.
 *
 * @param {ClassifyNodeExitOptions} options - The exit code, the spawn error, the stderr tail and the connection state.
 * @returns {NodeFailure} The kind, its fixed message, the detail and whether a retry is planned.
 */
export function classifyNodeExit(options: ClassifyNodeExitOptions): NodeFailure {
  if (options.spawnErrorCode !== null) return sshUnavailableFailure({ spawnErrorCode: options.spawnErrorCode })
  return buildNodeFailure({ kind: exitFailureKind(options), stderrTail: options.stderrTail })
}

/**
 * Returns the failure of a capability probe (113.a.2.11 §5), or null when the Slo on the node runs a desktop helper.
 *
 * Exit 0 with stdout `1` (white space around it ignored) is the only answer that supports the helper. Any other
 * exit or stdout gives `helper_unsupported` with no retry. The exception is what ssh itself reports: a timeout, a
 * local ssh that did not start, a refused host key or login, a shell that does not find `slo`, and exit 255, which
 * is ssh failing to reach the node. Those keep their §5.3 kinds, because the user must fix a different thing.
 *
 * @param {ClassifyCapabilityProbeOptions} options - The probe's result and the stderr tail of the probe child.
 * @returns {NodeFailure | null} The failure, or null when the probe proves that a desktop helper runs there.
 */
export function classifyCapabilityProbe({ result, stderrTail }: ClassifyCapabilityProbeOptions): NodeFailure | null {
  if (result.timedOut) return buildNodeFailure({ kind: 'timeout', stderrTail })
  if (result.exit.spawnErrorCode !== null) return sshUnavailableFailure({ spawnErrorCode: result.exit.spawnErrorCode })
  if (result.exit.code === 0) {
    if (result.stdout.trim() === SUPPORTED_CAPABILITY_ANSWER) return null
    return buildNodeFailure({ kind: 'helper_unsupported', stderrTail })
  }
  return buildNodeFailure({ kind: capabilityFailureKind({ exitCode: result.exit.code, stderrTail }), stderrTail })
}

/**
 * Returns the failure the local node shows once its helper has stopped (113.a.2.11 §3, §5). Exit 75 says that
 * another desktop helper runs for this OS user, and exit 73 that the helper could not create its instance lock.
 * Both carry the helper's stderr line as the detail. Every other exit keeps {@link LOCAL_HELPER_STOPPED_FAILURE}.
 *
 * @param {ClassifyLocalHelperExitOptions} options - The exit code and the stderr tail of the local helper.
 * @returns {NodeFailure} The failure to show for the local node. It never plans a retry.
 */
export function classifyLocalHelperExit({ exitCode, stderrTail }: ClassifyLocalHelperExitOptions): NodeFailure {
  const refusalKind: NodeFailureKind | null = helperRefusalKind({ exitCode })
  if (refusalKind === null) return LOCAL_HELPER_STOPPED_FAILURE
  return buildNodeFailure({ kind: refusalKind, stderrTail })
}

/**
 * Returns the failure of a probe that rejected, by rules 1 and 2 of §5.3.
 *
 * An unsupported answer and any other error code from the helper mean the Slo on the node is not
 * the one Slo Desktop expects. A probe that fails because the helper is unavailable has no failure of
 * its own: the child's exit decides.
 *
 * @param {ClassifyProbeErrorOptions} options - The rejection and the stderr tail.
 * @returns {NodeFailure | null} The failure, or null when the child's exit must classify the attempt.
 */
export function classifyProbeError(options: ClassifyProbeErrorOptions): NodeFailure | null {
  const code: DesktopErrorCode | null = options.error instanceof DesktopBridgeError ? options.error.code : null
  if (code === 'helper_unavailable') return null
  if (code === 'helper_timeout') return buildNodeFailure({ kind: 'timeout', stderrTail: options.stderrTail })
  // `unsupported_version`, `internal_error` (an answer that breaks the contract) and any other code.
  return buildNodeFailure({ kind: 'helper_unsupported', stderrTail: options.stderrTail })
}

/**
 * Returns the last non-empty stderr line as plain text, for the `detail` of a failure.
 *
 * ANSI sequences and control characters are removed first, so a line that holds only them is empty.
 * The result is cut to 200 characters without splitting a surrogate pair.
 *
 * @param {{ readonly stderrTail: string }} input - The stderr tail of the current attempt.
 * @returns {string | null} The cleaned line, or null when no line has visible text.
 */
export function stderrDetail({ stderrTail }: { readonly stderrTail: string }): string | null {
  const visibleLines: string[] = stderrTail
    .split('\n')
    .map((line: string): string => cleanStderrLine({ line }))
    .filter((line: string): boolean => line !== '')
  const lastVisibleLine: string | undefined = visibleLines.at(-1)
  if (lastVisibleLine === undefined) return null
  return cutToLength({ text: lastVisibleLine, maxLength: DETAIL_MAX_CHARS })
}

/**
 * The kind of a helper that refused to start by its own exit code (113.a.2.11 §3): 75 when another desktop helper
 * runs, 73 when the instance lock cannot be created. Null for every other exit.
 */
function helperRefusalKind({ exitCode }: { readonly exitCode: number | null }): NodeFailureKind | null {
  if (exitCode === HELPER_ALREADY_RUNNING_EXIT_CODE) return 'helper_already_running'
  if (exitCode === HELPER_LOCK_UNAVAILABLE_EXIT_CODE) return 'helper_lock_unavailable'
  return null
}

/**
 * The first matching rule for an exit of an ssh that started. Exits 75 and 73 come first (113.a.2.11 §3): the
 * helper refused to start, so it is not a lost connection whatever the node state was. Then rules 4 to 10 of
 * §5.3, in the spec's order.
 */
function exitFailureKind({
  exitCode,
  stderrTail,
  wasConnected
}: Omit<ClassifyNodeExitOptions, 'spawnErrorCode'>): NodeFailureKind {
  const refusalKind: NodeFailureKind | null = helperRefusalKind({ exitCode })
  if (refusalKind !== null) return refusalKind
  if (wasConnected) return 'connection_lost'
  if (HOST_KEY_STDERR_PATTERN.test(stderrTail)) return 'host_key_rejected'
  if (AUTH_STDERR_PATTERN.test(stderrTail)) return 'auth_failed'
  if (isSloNotFound({ exitCode, stderrTail })) return 'slo_not_found'
  if (isHelperUnsupported({ exitCode, stderrTail })) return 'helper_unsupported'
  if (exitCode === SSH_OWN_FAILURE_EXIT_CODE) return 'unreachable'
  return 'connection_lost'
}

/**
 * The kind of a capability probe that ended without the answer `1` (113.a.2.11 §5). Ssh's own failures keep the
 * kinds of §5.3. Any other exit means the Slo is not one that runs a desktop helper.
 */
function capabilityFailureKind({
  exitCode,
  stderrTail
}: {
  readonly exitCode: number | null
  readonly stderrTail: string
}): NodeFailureKind {
  if (HOST_KEY_STDERR_PATTERN.test(stderrTail)) return 'host_key_rejected'
  if (AUTH_STDERR_PATTERN.test(stderrTail)) return 'auth_failed'
  if (isSloNotFound({ exitCode, stderrTail })) return 'slo_not_found'
  if (exitCode === SSH_OWN_FAILURE_EXIT_CODE) return 'unreachable'
  return 'helper_unsupported'
}

/**
 * The failure of a local ssh that did not start. No retry: the same executable fails the same way until the
 * user fixes it.
 */
function sshUnavailableFailure({ spawnErrorCode }: { readonly spawnErrorCode: string }): NodeFailure {
  return nodeFailureOf({ kind: 'ssh_unavailable', detail: `ssh did not start (${spawnErrorCode}).` })
}

/** A shell that cannot find `slo` exits 126 or 127. The stderr text counts only when ssh itself did not fail. */
function isSloNotFound({
  exitCode,
  stderrTail
}: {
  readonly exitCode: number | null
  readonly stderrTail: string
}): boolean {
  if (exitCode !== null && SLO_NOT_FOUND_EXIT_CODES.includes(exitCode)) return true
  return exitCode !== SSH_OWN_FAILURE_EXIT_CODE && SLO_NOT_FOUND_STDERR_PATTERN.test(stderrTail)
}

/** An older `slo` has no `desktop-helper` command and says so, usually with exit code 2. */
function isHelperUnsupported({
  exitCode,
  stderrTail
}: {
  readonly exitCode: number | null
  readonly stderrTail: string
}): boolean {
  if (exitCode === HELPER_UNSUPPORTED_EXIT_CODE) return true
  return HELPER_UNSUPPORTED_STDERR_PATTERN.test(stderrTail)
}

function buildNodeFailure({
  kind,
  stderrTail
}: {
  readonly kind: NodeFailureKind
  readonly stderrTail: string
}): NodeFailure {
  return nodeFailureOf({ kind, detail: stderrDetail({ stderrTail }) })
}

/** The failure of a kind: its fixed message, the given detail, and whether the kind retries by itself. */
function nodeFailureOf({ kind, detail }: { readonly kind: NodeFailureKind; readonly detail: string | null }): NodeFailure {
  return { kind, message: NODE_FAILURE_MESSAGES[kind], detail, willRetry: RETRYABLE_FAILURE_KINDS.has(kind) }
}

function cleanStderrLine({ line }: { readonly line: string }): string {
  return line.replace(ANSI_ESCAPE_SEQUENCE_PATTERN, '').replace(CONTROL_CHARACTER_PATTERN, '').trim()
}

/**
 * Cuts text to at most `maxLength` UTF-16 units, the unit that `z.string().max` counts. A cut that
 * would leave the first half of a surrogate pair at the end drops that half.
 */
function cutToLength({ text, maxLength }: { readonly text: string; readonly maxLength: number }): string {
  if (text.length <= maxLength) return text
  const cut: string = text.slice(0, maxLength)
  return isHighSurrogate({ codeUnit: cut.charCodeAt(cut.length - 1) }) ? cut.slice(0, -1) : cut
}

function isHighSurrogate({ codeUnit }: { readonly codeUnit: number }): boolean {
  return codeUnit >= 0xd800 && codeUnit <= 0xdbff
}
