/**
 * The session host decisions that need no Electron API: when a stopped session may be resumed, and
 * which session a stop may reach (113.a.2.4 §6.5). `registerSessionHostIpc` calls them after it has
 * validated the request. They live here so the refusals can be tested without the Electron runtime.
 */
import { DesktopBridgeError, type HostStartResult, type LocalSessionSummary } from '../../shared/contract'
import type { DesktopCatalog } from '../catalog/desktopCatalog'
import type { SessionHostSupervisor } from './sessionHostSupervisor'

/**
 * Resumes a stopped session in its own project folder. The folder comes from the catalog's latest list.
 *
 * @param {{ sessionId: string; catalog: DesktopCatalog; supervisor: SessionHostSupervisor }} input - The session and the services to act with.
 * @returns {Promise<HostStartResult>} The start outcome from the supervisor.
 * @throws {DesktopBridgeError} `session_not_found` when the list has no such session, and
 * `session_is_running` when the session is headless: `slo run` or a workflow is running it.
 */
export async function resumeStoppedSession({
  sessionId,
  catalog,
  supervisor
}: {
  readonly sessionId: string
  readonly catalog: DesktopCatalog
  readonly supervisor: SessionHostSupervisor
}): Promise<HostStartResult> {
  const session: LocalSessionSummary = catalog.getListedSession({ sessionId })
  ensureSessionCanBeResumed({ session })
  return supervisor.start({ mode: 'resume', sessionId, workdir: session.projectPath })
}

/**
 * Stops a session this desktop hosts. Any other id is reported as not found.
 *
 * @param {{ sessionId: string; supervisor: SessionHostSupervisor }} input - The session to stop.
 * @throws {DesktopBridgeError} `session_not_found` when this desktop does not host the session.
 */
export async function stopHostedSession({
  sessionId,
  supervisor
}: {
  readonly sessionId: string
  readonly supervisor: SessionHostSupervisor
}): Promise<void> {
  ensureSessionIsHosted({ sessionId, supervisor })
  await supervisor.stop({ sessionId })
}

/**
 * A headless session has a running `slo run` or workflow. A host must not run a second copy of it.
 * A live session is left to the host, which reports `owned_elsewhere` when another process owns it.
 */
function ensureSessionCanBeResumed({ session }: { readonly session: LocalSessionSummary }): void {
  if (session.availability !== 'headless') return
  throw new DesktopBridgeError({
    code: 'session_is_running',
    message: 'This session is running in slo run or a workflow. Send when it finishes.'
  })
}

function ensureSessionIsHosted({
  sessionId,
  supervisor
}: {
  readonly sessionId: string
  readonly supervisor: SessionHostSupervisor
}): void {
  if (supervisor.hostedSessionIds().has(sessionId)) return
  throw new DesktopBridgeError({ code: 'session_not_found', message: 'This desktop does not host that session.' })
}
