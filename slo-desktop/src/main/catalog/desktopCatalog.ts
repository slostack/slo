import {
  DesktopBridgeError,
  LOCAL_NODE_ID,
  SIDEBAR_WIDTH_DEFAULT_PX,
  clampSidebarWidthPx,
  type DesktopPreferences,
  type LocalSessionSummary,
  type PreferencesUpdate,
  type SessionAvailability,
  type SessionReferenceInput,
  type SidebarSession
} from '../../shared/contract'
import type { CatalogDatabase } from './catalogDatabase'

/** Lists every session Slo knows about, with its current state. Main adapts the Slo helper to this. */
export interface SessionSource {
  listSessions(): Promise<LocalSessionSummary[]>
}

/**
 * Inputs for {@link DesktopCatalog}. The catalog owns the hide and preference rules;
 * the database owns only storage.
 */
export interface DesktopCatalogOptions {
  readonly database: CatalogDatabase
  readonly sessionSource: SessionSource
  /** Supplies the time written to `hidden_at` and `updated_at`. */
  readonly clock: () => Date
  /** Session ids this desktop is hosting now. Defaults to none. */
  readonly hostedSessionIds?: () => ReadonlySet<string>
}

interface RefreshedSessions {
  readonly sessions: readonly LocalSessionSummary[]
  /** Hidden ids after running sessions were restored, so these are stopped or no longer reported. */
  readonly hiddenSessionIds: ReadonlySet<string>
}

const NO_HOSTED_SESSION_IDS: ReadonlySet<string> = new Set()

const SIDEBAR_STATE_RANK: Record<SessionAvailability, number> = { live: 0, headless: 1, stopped: 2 }

/** Lowercase hyphenated UUID, the form Slo writes (`str(uuid4())`). One session gets one stored spelling. */
const CANONICAL_SESSION_ID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/

const UNSIGNED_INTEGER_PATTERN = /^\d+$/

/**
 * Owns what the desktop shows and remembers: which sessions are hidden and the saved preferences.
 *
 * Whether a session is running always comes from the session source (Slo). A hidden session that is
 * running is shown again on the next load.
 */
export class DesktopCatalog {
  private readonly database: CatalogDatabase
  private readonly sessionSource: SessionSource
  private readonly clock: () => Date
  private readonly hostedSessionIds: () => ReadonlySet<string>
  /** Full list from the latest load, including hidden rows. `hideSession` checks against it. */
  private latestSessions: readonly LocalSessionSummary[] = []

  constructor({
    database,
    sessionSource,
    clock,
    hostedSessionIds = (): ReadonlySet<string> => NO_HOSTED_SESSION_IDS
  }: DesktopCatalogOptions) {
    this.database = database
    this.sessionSource = sessionSource
    this.clock = clock
    this.hostedSessionIds = hostedSessionIds
  }

  /**
   * List the sidebar rows: every session Slo reports, minus the hidden stopped ones.
   *
   * Order is live, then headless, then stopped. Each group is newest first by `updatedAt`.
   * Also remembers the full list for `hideSession`.
   *
   * @returns {Promise<SidebarSession[]>} Visible rows. `hostedByThisDesktop` is true for hosted sessions.
   * @throws {DesktopBridgeError} Any error from the session source, such as `helper_unavailable`.
   */
  async listSidebarSessions(): Promise<SidebarSession[]> {
    const { sessions, hiddenSessionIds }: RefreshedSessions = await this.refreshSessions()
    const hostedIds: ReadonlySet<string> = this.hostedSessionIds()
    return sortForSidebar({ sessions: sessions.filter((session) => !hiddenSessionIds.has(session.sessionId)) }).map(
      (session: LocalSessionSummary): SidebarSession => ({
        ...session,
        nodeId: LOCAL_NODE_ID,
        hidden: false,
        hostedByThisDesktop: hostedIds.has(session.sessionId)
      })
    )
  }

  /**
   * List the hidden sessions that are still stopped, for the Settings page's Sessions section.
   *
   * @returns {Promise<LocalSessionSummary[]>} Hidden stopped sessions, in sidebar order.
   * @throws {DesktopBridgeError} Any error from the session source.
   */
  async listHiddenSessions(): Promise<LocalSessionSummary[]> {
    const { sessions, hiddenSessionIds }: RefreshedSessions = await this.refreshSessions()
    return sortForSidebar({ sessions: sessions.filter((session) => hiddenSessionIds.has(session.sessionId)) })
  }

  /**
   * Show a hidden session in the sidebar again. Restoring a session that is not hidden does nothing.
   *
   * @param {SessionReferenceInput} input - Session to restore.
   */
  unhideSession({ sessionId }: SessionReferenceInput): void {
    this.database.unhideSessions({ sessionIds: [sessionId] })
  }

  /**
   * Hide a stopped session from the sidebar. Hiding changes only the view; Slo data is untouched.
   *
   * Checks against the session list from the latest load. If the hidden session was the saved
   * selection, the selection is cleared.
   *
   * @param {SessionReferenceInput} input - Session to hide.
   * @throws {DesktopBridgeError} `session_not_found` when the session is not in the latest list, and
   * `session_is_running` when it is live or headless. Nothing is written in either case.
   */
  async hideSession({ sessionId }: SessionReferenceInput): Promise<void> {
    const session: LocalSessionSummary = this.getListedSession({ sessionId })
    this.ensureSessionIsStopped({ session })
    this.database.hideSession({ sessionId, hiddenAt: this.clock() })
    this.clearSelectionIfSelected({ sessionId })
  }

  /**
   * Read the desktop preferences. A stored value that fails validation is ignored and the default is used.
   *
   * @returns {DesktopPreferences} The saved selection or `null`, and the sidebar width in CSS pixels.
   */
  getPreferences(): DesktopPreferences {
    return {
      selectedSessionId: this.readSelectedSessionId(),
      sidebarWidthPx: this.readSidebarWidthPx()
    }
  }

  /**
   * Save the provided preferences and return the values that now apply.
   *
   * Only keys present on `update` are written. `selectedSessionId: null` deletes the saved selection.
   * `sidebarWidthPx` is rounded and clamped into the allowed range, never rejected. The whole update is
   * validated before anything is written.
   *
   * @param {PreferencesUpdate} update - Keys to change. Keys left out keep their saved value.
   * @returns {DesktopPreferences} The preferences after the update.
   * @throws {DesktopBridgeError} `invalid_request` when `selectedSessionId` is not a canonical UUID or
   * `sidebarWidthPx` is NaN.
   */
  savePreferences(update: PreferencesUpdate): DesktopPreferences {
    this.ensurePreferencesUpdateIsValid({ update })
    const updatedAt: Date = this.clock()
    if (update.selectedSessionId !== undefined) {
      this.database.savePreference({ key: 'selected_session_id', value: update.selectedSessionId, updatedAt })
    }
    if (update.sidebarWidthPx !== undefined) {
      this.database.savePreference({
        key: 'sidebar_width_px',
        value: String(clampSidebarWidthPx({ widthPx: update.sidebarWidthPx })),
        updatedAt
      })
    }
    return this.getPreferences()
  }

  /**
   * Read the session list from Slo, remember it for `hideSession`, and un-hide the sessions that are running.
   */
  private async refreshSessions(): Promise<RefreshedSessions> {
    const sessions: LocalSessionSummary[] = await this.sessionSource.listSessions()
    this.latestSessions = sessions
    this.unhideRunningSessions({ sessions })
    return { sessions, hiddenSessionIds: this.database.listHiddenSessionIds() }
  }

  /**
   * Un-hide every hidden session that Slo reports as live or headless.
   *
   * Runs on every load. Only hidden ids are written, so a refresh with nothing to restore writes nothing.
   */
  private unhideRunningSessions({ sessions }: { sessions: readonly LocalSessionSummary[] }): void {
    const hiddenSessionIds: ReadonlySet<string> = this.database.listHiddenSessionIds()
    const runningHiddenSessionIds: string[] = sessions
      .filter(
        (session: LocalSessionSummary): boolean =>
          isSessionRunning({ availability: session.availability }) && hiddenSessionIds.has(session.sessionId)
      )
      .map((session: LocalSessionSummary): string => session.sessionId)
    this.database.unhideSessions({ sessionIds: runningHiddenSessionIds })
  }

  /**
   * Find a session in the list from the latest load. Hidden sessions are included, so a hidden session
   * can still be resumed.
   *
   * @param {SessionReferenceInput} input - Session to find.
   * @returns {LocalSessionSummary} The session as Slo last reported it.
   * @throws {DesktopBridgeError} `session_not_found` when the latest list has no such session.
   */
  getListedSession({ sessionId }: SessionReferenceInput): LocalSessionSummary {
    const session: LocalSessionSummary | undefined = this.latestSessions.find(
      (candidate: LocalSessionSummary): boolean => candidate.sessionId === sessionId
    )
    if (session === undefined) {
      throw new DesktopBridgeError({
        code: 'session_not_found',
        message: 'Session is not in the current session list.'
      })
    }
    return session
  }

  private ensureSessionIsStopped({ session }: { session: LocalSessionSummary }): void {
    if (!isSessionRunning({ availability: session.availability })) return
    throw new DesktopBridgeError({ code: 'session_is_running', message: 'A running session cannot be hidden.' })
  }

  private clearSelectionIfSelected({ sessionId }: { sessionId: string }): void {
    if (this.readSelectedSessionId() !== sessionId) return
    this.database.savePreference({ key: 'selected_session_id', value: null, updatedAt: this.clock() })
  }

  private readSelectedSessionId(): string | null {
    const storedSessionId: string | null = this.database.getPreference({ key: 'selected_session_id' })
    if (storedSessionId === null || !isCanonicalSessionId({ value: storedSessionId })) return null
    return storedSessionId
  }

  private readSidebarWidthPx(): number {
    const storedWidth: string | null = this.database.getPreference({ key: 'sidebar_width_px' })
    if (storedWidth === null || !UNSIGNED_INTEGER_PATTERN.test(storedWidth)) return SIDEBAR_WIDTH_DEFAULT_PX
    return clampSidebarWidthPx({ widthPx: Number(storedWidth) })
  }

  private ensurePreferencesUpdateIsValid({ update }: { update: PreferencesUpdate }): void {
    if (typeof update.selectedSessionId === 'string' && !isCanonicalSessionId({ value: update.selectedSessionId })) {
      throw new DesktopBridgeError({
        code: 'invalid_request',
        message: 'Selected session id must be a canonical UUID.'
      })
    }
    if (typeof update.sidebarWidthPx === 'number' && Number.isNaN(update.sidebarWidthPx)) {
      throw new DesktopBridgeError({ code: 'invalid_request', message: 'Sidebar width must be a number.' })
    }
  }
}

function isSessionRunning({ availability }: { availability: SessionAvailability }): boolean {
  return availability === 'live' || availability === 'headless'
}

/** Newest first by `updatedAt` within each state; live before headless before stopped. */
function sortForSidebar({ sessions }: { sessions: readonly LocalSessionSummary[] }): LocalSessionSummary[] {
  return [...sessions].sort(
    (left: LocalSessionSummary, right: LocalSessionSummary): number =>
      SIDEBAR_STATE_RANK[left.availability] - SIDEBAR_STATE_RANK[right.availability] ||
      Date.parse(right.updatedAt) - Date.parse(left.updatedAt)
  )
}

function isCanonicalSessionId({ value }: { value: string }): boolean {
  return CANONICAL_SESSION_ID_PATTERN.test(value)
}
