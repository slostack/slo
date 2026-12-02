/**
 * Builds the `ssh` commands that reach a remote node: the capability probe (113.a.2.11 §5) and the
 * `slo desktop-helper` child (113.a.2.9 §5.1).
 *
 * ssh joins the remote command into one string for the remote login shell. The argv built here is
 * therefore safe only because every address field passes `AddRemoteNodeInputSchema` first (§4.2, §9).
 */
import { AddRemoteNodeInputSchema, type AddRemoteNodeInput } from '../../shared/contract'
import type { RemoteNodeRow } from '../catalog/catalogDatabase'
import type { ProcessCommand } from '../process/lineProcess'

/** ssh gives up on an unreachable node after this many seconds (`ConnectTimeout`). */
export const SSH_CONNECT_TIMEOUT_S: number = 10

/** Seconds of silence before ssh probes the link (`ServerAliveInterval`). */
export const SSH_SERVER_ALIVE_INTERVAL_S: number = 15

/** Unanswered probes before ssh ends the connection, so a dead link ends within about 45 seconds. */
export const SSH_SERVER_ALIVE_COUNT_MAX: number = 3

/** The remote `slo` command for a node that has no `sloPath`. */
export const DEFAULT_REMOTE_SLO_PATH: string = 'slo'

/** The local ssh executable when `SLO_DESKTOP_SSH_PATH` does not name one. Looked up on PATH. */
const DEFAULT_SSH_EXECUTABLE: string = 'ssh'

const REMOTE_HELPER_SUBCOMMAND: string = 'desktop-helper'
/** The top-level option that answers the capability probe without starting anything (113.a.2.11 §3). */
const REMOTE_CAPABILITY_PROBE_OPTION: string = '--desktop-helper-protocol'
const INVALID_ADDRESS_MESSAGE: string = 'Remote node address is not valid.'

/**
 * Options that every remote helper command carries. They keep the session free of prompts, terminal
 * input and forwarded ports (§5.1). The order matches the spec.
 */
const FIXED_SSH_OPTION_ARGUMENTS: readonly string[] = [
  '-T',
  '-e',
  'none',
  '-o',
  'BatchMode=yes',
  '-o',
  `ConnectTimeout=${SSH_CONNECT_TIMEOUT_S}`,
  '-o',
  `ServerAliveInterval=${SSH_SERVER_ALIVE_INTERVAL_S}`,
  '-o',
  `ServerAliveCountMax=${SSH_SERVER_ALIVE_COUNT_MAX}`,
  '-o',
  'ClearAllForwardings=yes',
  '-o',
  'PermitLocalCommand=no'
]

/** Inputs for {@link buildRemoteHelperCommand}. */
export interface BuildRemoteHelperCommandOptions {
  /** The ssh executable and any leading arguments, such as a test script. */
  readonly ssh: ProcessCommand
  /** The saved node whose address becomes the ssh arguments. */
  readonly node: RemoteNodeRow
}

/** Inputs for {@link formatNodeTarget}. */
export interface FormatNodeTargetOptions {
  readonly node: RemoteNodeRow
}

/**
 * Returns the ssh command that starts `slo desktop-helper` on a remote node.
 *
 * The address is validated again here, because the stored row is the only input that reaches argv.
 * Leading arguments of `ssh` come first, then the §5.1 options. The user and host are passed as
 * separate arguments (`-l` and the host after `--`), never as `user@host`.
 *
 * @param {BuildRemoteHelperCommandOptions} options - The ssh command and the saved node.
 * @returns {ProcessCommand} The executable and the full argument list. Spawn it without a shell.
 * @throws {Error} `Remote node address is not valid.` when the row fails `AddRemoteNodeInputSchema`.
 */
export function buildRemoteHelperCommand({ ssh, node }: BuildRemoteHelperCommandOptions): ProcessCommand {
  return buildRemoteSloCommand({ ssh, node, sloArguments: [REMOTE_HELPER_SUBCOMMAND] })
}

/**
 * Returns the ssh command of the capability probe (113.a.2.11 §5): the same fixed options and address as the
 * helper command, with `slo --desktop-helper-protocol` as the remote command. The probe starts nothing on the node.
 *
 * @param {BuildRemoteHelperCommandOptions} options - The ssh command and the saved node.
 * @returns {ProcessCommand} The executable and the full argument list. Spawn it without a shell.
 * @throws {Error} `Remote node address is not valid.` when the row fails `AddRemoteNodeInputSchema`.
 */
export function buildRemoteCapabilityProbeCommand({ ssh, node }: BuildRemoteHelperCommandOptions): ProcessCommand {
  return buildRemoteSloCommand({ ssh, node, sloArguments: [REMOTE_CAPABILITY_PROBE_OPTION] })
}

/**
 * Returns the ssh executable for the desktop. `SLO_DESKTOP_SSH_PATH` overrides `ssh` on PATH, because a
 * Finder-launched app may not inherit the user's PATH (113.a.2.9 §4.3). A blank value counts as unset:
 * Node refuses to spawn an empty executable by throwing, which would stop the desktop at launch.
 *
 * @returns {ProcessCommand} The executable with no leading arguments.
 */
export function defaultSshCommand(): ProcessCommand {
  const configuredPath: string = process.env.SLO_DESKTOP_SSH_PATH?.trim() ?? ''
  return { executable: configuredPath === '' ? DEFAULT_SSH_EXECUTABLE : configuredPath, args: [] }
}

/**
 * Returns the address of a node as the user sees it: `[user@]host[:port]`.
 *
 * Parts that were not set are left out. An IPv6 host is bracketed only when a port follows it, so
 * `[2001:db8::1]:2222` is unambiguous while `2001:db8::1` stays as typed.
 *
 * @param {FormatNodeTargetOptions} options - The saved node.
 * @returns {string} The target shown in the sidebar.
 */
export function formatNodeTarget({ node }: FormatNodeTargetOptions): string {
  const userPrefix: string = node.sshUser === null ? '' : `${node.sshUser}@`
  const hostText: string = node.sshPort !== null && node.sshHost.includes(':') ? `[${node.sshHost}]` : node.sshHost
  const portSuffix: string = node.sshPort === null ? '' : `:${node.sshPort}`
  return `${userPrefix}${hostText}${portSuffix}`
}

/**
 * Validates the stored address, then builds
 * `<ssh args> <fixed options> <optional groups> -- <host> <slo> <sloArguments>`.
 * The remote command is the Slo path followed by the given arguments; no other text reaches the remote shell.
 */
function buildRemoteSloCommand({
  ssh,
  node,
  sloArguments
}: {
  readonly ssh: ProcessCommand
  readonly node: RemoteNodeRow
  readonly sloArguments: readonly string[]
}): ProcessCommand {
  const validation = AddRemoteNodeInputSchema.safeParse(toAddressInput({ node }))
  if (!validation.success) throw new Error(INVALID_ADDRESS_MESSAGE)
  const address: AddRemoteNodeInput = validation.data
  const remoteArguments: string[] = [
    ...FIXED_SSH_OPTION_ARGUMENTS,
    ...optionalArguments({ address }),
    '--',
    address.sshHost,
    address.sloPath ?? DEFAULT_REMOTE_SLO_PATH,
    ...sloArguments
  ]
  return { executable: ssh.executable, args: [...ssh.args, ...remoteArguments] }
}

function toAddressInput({ node }: { readonly node: RemoteNodeRow }): AddRemoteNodeInput {
  return {
    label: node.label,
    sshHost: node.sshHost,
    sshPort: node.sshPort,
    sshUser: node.sshUser,
    identityFile: node.identityFile,
    sloPath: node.sloPath
  }
}

/** The `-p`, `-l` and `-i` groups. A group is left out when its field is null, so the user's ssh config applies. */
function optionalArguments({ address }: { readonly address: AddRemoteNodeInput }): string[] {
  return [
    ...(address.sshPort === null ? [] : ['-p', String(address.sshPort)]),
    ...(address.sshUser === null ? [] : ['-l', address.sshUser]),
    ...(address.identityFile === null ? [] : ['-i', address.identityFile, '-o', 'IdentitiesOnly=yes'])
  ]
}
