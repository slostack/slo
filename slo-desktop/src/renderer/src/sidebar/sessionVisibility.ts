import type { SidebarSession } from '../../../shared/contract'

/**
 * Whether a session is still running work (113.a.2.12). The finished sub-agent filter that used it was removed
 * with the nested sidebar (114 §5.5); the agent badge and the spawn chips read it now.
 */

/**
 * Tells whether a session is in progress: it runs, and it is not idle.
 *
 * `availability` `stopped` means the session does not run, so it is never in progress, whatever its activity says.
 * `activity` `idle` is the only state that is finished while the session runs. `unknown` is not idle, so it counts
 * as in progress: a session the helper cannot read stays visible rather than being hidden as finished.
 */
export function isSessionInProgress({ session }: { readonly session: SidebarSession }): boolean {
  return session.availability !== 'stopped' && session.activity !== 'idle'
}
