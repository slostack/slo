/**
 * Builds the main-process services that outlive any one window: the Slo helper, the desktop catalog,
 * the session host supervisor and the node directory (the local node and every saved remote node).
 * index.ts wires them to windows. This file owns how they are built and the order in which they close.
 */
import type { HelperEventFrame } from './helper/helperContract'
import { defaultHelperCommand, SloHelperProcess } from './helper/sloHelperProcess'
import { CatalogDatabase } from './catalog/catalogDatabase'
import { DesktopCatalog, type SessionSource } from './catalog/desktopCatalog'
import { NodeDirectory } from './nodes/nodeDirectory'
import { classifyLocalHelperExit, LOCAL_HELPER_STOPPED_FAILURE } from './nodes/nodeFailure'
import { RemoteNodeCatalog } from './nodes/remoteNodeCatalog'
import { defaultSshCommand } from './nodes/sshCommand'
import { STDERR_TAIL_MAX_CHARS, type RemoteNodeTimings } from './nodes/remoteNodeConnection'
import type { ProcessCommand, ProcessExit } from './process/lineProcess'
import { defaultSessionHostCommand, SessionHostSupervisor } from './sessionHost/sessionHostSupervisor'
import type { HelperStatus, HostStoppedNotice, LocalSessionSummary, NodeFailure, NodeView } from '../shared/contract'

/** Inputs for {@link createDesktopRuntime}. Callbacks deliver events to whichever window is open. */
export interface DesktopRuntimeOptions {
  /** Absolute path of the desktop catalog file (`desktop.db`). */
  readonly catalogFilePath: string
  readonly onHelperEvent: (frame: HelperEventFrame) => void
  readonly onHelperExit: (input: { readonly code: number | null }) => void
  readonly onHostStopped: (notice: HostStoppedNotice) => void
  /** Receives a node's view when its state, failure or planned attempt time changes (113.a.2.9 §5.5). */
  readonly onNodeStatus: (view: NodeView) => void
  /** The local helper's status. The local node's view follows it. */
  readonly localStatus: () => HelperStatus
  /** The ssh command of the remote nodes. Defaults to {@link defaultSshCommand}. Tests pass a fake ssh. */
  readonly ssh?: ProcessCommand
  /** Overrides the waits of the remote connections. Tests pass short values. */
  readonly nodeTimings?: RemoteNodeTimings
}

/** The services built by {@link createDesktopRuntime}. */
export interface DesktopRuntime {
  /** Created but not started. The caller starts it once the window is ready. */
  readonly helper: SloHelperProcess
  readonly hosts: SessionHostSupervisor
  readonly catalog: DesktopCatalog
  /** Every node: the local node and the saved remote nodes. Created with the runtime; connections start on request. */
  readonly nodes: NodeDirectory
  /**
   * Stops every session host and every remote node in parallel, then the helper, then closes the catalog file.
   * Resolves once all of them have finished. Each step runs even when an earlier one fails, and the first
   * failure is rethrown after the rest have finished.
   */
  close(): Promise<void>
}

/**
 * Opens the catalog and builds the services. Throws when the catalog file cannot be opened; in that
 * case nothing has been started.
 *
 * @param {DesktopRuntimeOptions} options - The catalog file, the event callbacks, and the local status.
 * @returns {DesktopRuntime} The services, ready to start.
 */
export function createDesktopRuntime(options: DesktopRuntimeOptions): DesktopRuntime {
  // The failure of the local node after its helper stopped. A helper that refused to start (exit 75 or 73) says
  // why in its last stderr line, so the tail of the current run is kept until that run exits (113.a.2.11 §3, §5).
  let localHelperFailure: NodeFailure = LOCAL_HELPER_STOPPED_FAILURE
  let localHelperStderrTail: string = ''
  const helper = new SloHelperProcess({
    command: defaultHelperCommand(),
    onEvent: options.onHelperEvent,
    onExit: (exit: ProcessExit): void => {
      localHelperFailure = classifyLocalHelperExit({ exitCode: exit.code, stderrTail: localHelperStderrTail })
      localHelperStderrTail = ''
      options.onHelperExit(exit)
    },
    onStderr: (chunk: string): void => {
      localHelperStderrTail = `${localHelperStderrTail}${chunk}`.slice(-STDERR_TAIL_MAX_CHARS)
    }
  })
  const hosts = new SessionHostSupervisor({
    command: defaultSessionHostCommand(),
    onHostStopped: options.onHostStopped
  })
  const database = CatalogDatabase.open({ filePath: options.catalogFilePath })
  const catalog = new DesktopCatalog({
    database,
    sessionSource: sessionSourceFromHelper({ helper }),
    clock: (): Date => new Date(),
    hostedSessionIds: (): ReadonlySet<string> => hosts.hostedSessionIds()
  })
  const nodes = new NodeDirectory({
    catalog: new RemoteNodeCatalog({ database, clock: (): Date => new Date() }),
    localHelper: (): SloHelperProcess => helper,
    localStatus: options.localStatus,
    localFailure: (): NodeFailure => localHelperFailure,
    ssh: options.ssh ?? defaultSshCommand(),
    clock: (): Date => new Date(),
    onNodeStatus: options.onNodeStatus,
    onHelperEvent: options.onHelperEvent,
    timings: options.nodeTimings
  })
  return {
    helper,
    hosts,
    catalog,
    nodes,
    close: async (): Promise<void> => {
      // Each step runs even when an earlier one fails, so the helper and the catalog are never left open.
      try {
        rethrowFirstFailure(await Promise.allSettled([hosts.stopAll(), nodes.closeAll()]))
      } finally {
        try {
          await helper.stop()
        } finally {
          database.close()
        }
      }
    }
  }
}

/** Adapts the helper's `list_sessions` operation to the catalog's session source. */
function sessionSourceFromHelper({ helper }: { readonly helper: SloHelperProcess }): SessionSource {
  return {
    listSessions: (): Promise<LocalSessionSummary[]> => helper.request({ operation: 'list_sessions', payload: {} })
  }
}

/**
 * Throws the reason of the first rejected step, after every step has settled. Does nothing when all succeeded.
 *
 * @param {PromiseSettledResult<void>[]} results - The settled outcomes of the parallel shutdown steps.
 * @throws {unknown} The reason of the first rejected step.
 */
function rethrowFirstFailure(results: readonly PromiseSettledResult<void>[]): void {
  const firstFailure: PromiseRejectedResult | undefined = results.find(
    (result: PromiseSettledResult<void>): result is PromiseRejectedResult => result.status === 'rejected'
  )
  if (firstFailure !== undefined) throw firstFailure.reason
}
