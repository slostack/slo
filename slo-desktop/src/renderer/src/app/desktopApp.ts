import '../styles/app.css'
import {
  LOCAL_NODE_ID,
  SIDEBAR_WIDTH_DEFAULT_PX,
  type AddRemoteNodeInput,
  type DesktopPreferences,
  type HelperStatus,
  type HistoryPage,
  type HostStartResult,
  type HostStoppedNotice,
  type LocalSessionSummary,
  type NodeId,
  type NodeReferenceInput,
  type NodeView,
  type ProviderSignInUpdate,
  type RemoteNodeReferenceInput,
  type SessionRef,
  type SessionSettings,
  type SidebarSession,
  type SloDesktopBridge
} from '../../../shared/contract'
import { ProviderAuthenticationDialog } from '../auth/providerAuthenticationDialog'
import { ProviderSignInFlow, type ProviderSignInView } from '../auth/providerSignInFlow'
import { ChatActions } from '../chat/chatActions'
import type { ChatEntry, ChatTranscript, SettingsLineChatEntry, ToolChatRow } from '../chat/chatTranscript'
import { ChatView } from '../chat/chatView'
import { interpretCommandLine, type CommandLineInterpretation, type WindowCommandAction } from '../chat/windowCommands'
import { Composer, type ComposerAvailability, type ComposerSubmission } from '../chat/composer'
import { SettingsChangeTracker, type SettingsChangeTimings } from '../chat/settingsChangeTracker'
import {
  SettingsChips,
  type PendingSettingsChange,
  type SettingsChipName,
  type SettingsChipsState,
  type SettingsChoice
} from '../chat/settingsChips'
import { buildElement } from '../dom/buildElement'
import { AddNodePanel } from '../nodes/addNodeForm'
import { NodeRoster, type NodeTransition } from '../nodes/nodeRoster'
import { isSameSessionRef, sessionKeyOf } from '../nodes/sessionRef'
import { createSpawnChipsSection } from '../chat/sections/spawnChipsSection'
import { createChatToolRowSections, type ToolRowSections } from '../chat/toolRowSections'
import { resolveSelection, type ResolvedSelection } from '../session/resolveSelection'
import { SessionFollowManager, type FollowedUpdate, type FollowPosition, type ReconcileOutcome } from '../session/sessionFollowManager'
import { SessionTabStrip } from '../session/sessionTabStrip'
import {
  buildSessionTabSet,
  firstAgentTabOf,
  lastTurnStateOf,
  layoutTabRows,
  tabStatusOf,
  type SessionTab,
  type SessionTabSet,
  type TabStatus
} from '../session/sessionTabs'
import { spawnChipsByRowKey, type SpawnChip } from '../session/spawnLinks'
import { MAX_CONCURRENT_FOLLOWS, planTabFollows, type TabFollowPlan } from '../session/tabFollowPlanner'
import { TabOrderBook } from '../session/tabOrderBook'
import { UnreadTracker, type TabActivityMarker } from '../session/unreadTracker'
import { SettingsView } from '../settings/settingsView'
import { SessionSidebar } from '../sidebar/sessionSidebar'
import { describeError } from './bridgeErrors'
import { EditorWiring } from './editorWiring'
import { buildComposerSlashCommands } from './composerSlashCommands'
import { SUB_AGENT_READ_ONLY_REASON, composerAvailabilityFor, remoteReadOnlyReasonOf } from './composerAvailability'
import { HelperBanner } from './helperBanner'
import { PromptDispatcher, type PromptDispatchOutcome } from './promptDispatcher'
import { Toast } from './toast'
import { TranscriptBook } from './transcriptBook'

/** Sidebar refresh cadence. A refresh also runs when the window gains focus (113.a.2.1 §7.2). */
export const SIDEBAR_REFRESH_INTERVAL_MS: number = 5_000

/** The reason `main` reports when the renderer asked for the stop (113.a.2.4 §7.1). Any other reason is unexpected. */
const SHUTDOWN_REQUESTED_REASON: string = 'shutdown_requested'
const STOPPED_UNEXPECTEDLY_NOTICE: string = 'Session stopped unexpectedly. Prompts already queued stay queued.'
const LOADING_NOTICE: string = 'Loading conversation…'
const DEFAULT_PREFERENCES: DesktopPreferences = { selectedSessionId: null, sidebarWidthPx: SIDEBAR_WIDTH_DEFAULT_PX }

export interface DesktopAppOptions {
  readonly bridge: SloDesktopBridge
  readonly root: HTMLElement
  /** How a pending settings change is followed. Tests pass short real values; production uses the defaults. */
  readonly settingsTimings?: SettingsChangeTimings
  /** 114.b.S2: milliseconds since the epoch, read on every sidebar render. Defaults to `Date.now`; tests fix it. */
  readonly clock?: () => number
}

/**
 * A session to select once the helper lists it (113.a.2.3 §6.4, 113.a.2.4 §6.5). The saved selection
 * and a new session are both local, so `nodeId` is the local node in practice.
 * - `clear_saved`: a saved selection the helper no longer lists is cleared.
 * - `wait`: a session just created may not be listed yet, so keep waiting for it.
 */
interface PendingSelection {
  readonly nodeId: NodeId
  readonly sessionId: string
  readonly ifMissing: 'clear_saved' | 'wait'
}

/**
 * The app orchestrator. It owns the selected session, the sidebar and the chat, and turns user
 * actions into bridge calls (113.a.2.1 §5.1, 113.a.2.3 §6.4, 113.a.2.4 §6.5, 113.a.2.9 §7).
 *
 * Selecting a session reads its history from sequence 0, then follows from the last applied
 * sequence. Each async step carries a version number, so an answer for a previous selection is dropped.
 * Sessions are identified by their reference (node and session id), never by the session id alone.
 *
 * Sub-agent tabs (114 §5): the **selected session** is always a root (sidebar highlight, saved preference,
 * prompts, Stop, settings chips); the **viewed session** is the active tab of that root (transcript, header,
 * composer state). `SessionFollowManager` owns every live follow; after each list refresh and tab change the
 * app plans the follows of the root's tabs under the node's budget and reconciles them.
 */
export class DesktopApp {
  private readonly bridge: SloDesktopBridge
  private readonly root: HTMLElement
  private readonly transcripts: TranscriptBook = new TranscriptBook()
  private readonly chatView: ChatView
  private readonly chatActions: ChatActions
  private readonly sessionSidebar: SessionSidebar
  private readonly helperBanner: HelperBanner
  private readonly toast: Toast = new Toast()
  private readonly composer: Composer
  private readonly promptDispatcher: PromptDispatcher
  private readonly settingsChips: SettingsChips
  private readonly settingsTracker: SettingsChangeTracker
  /** The provider sign-in state machine (113.a.2.8). The dialog renders its view; `receiveUpdate` takes the helper's updates. */
  private readonly providerSignIn: ProviderSignInFlow
  private readonly providerDialog: ProviderAuthenticationDialog
  /** The nodes the sidebar shows, with their latest views (113.a.2.9 §7.1). */
  private readonly nodes: NodeRoster = new NodeRoster()
  /** The "Add remote node" panel (113.a.2.9 §7.2). It is appended to the root when the app starts. */
  private readonly addNodePanel: AddNodePanel
  /** The editor panel right of the chat (114.a.4); `/code` opens files through it. */
  private readonly editor: EditorWiring
  /** The Settings page (114.b.S): the node's saved settings and user skills. */
  private readonly settingsView: SettingsView
  /** Numbers each node list read, like the session list. A status event or a removal overtakes the reads in flight. */
  private latestNodeListRequest: number = 0
  private appliedNodeListRequest: number = 0
  /** The last settings read for one session. Chips show it only while that session is selected. */
  private sessionSettings: { readonly session: SessionRef; readonly settings: SessionSettings } | null = null
  private pendingSettings: PendingSettingsChange | null = null
  /** Numbers each settings read. Answers can arrive out of order, so only a newer read may apply. */
  private latestSettingsRead: number = 0
  private appliedSettingsRead: number = 0
  private appliedSettingsChipsSignature: string | null = null
  private sessions: readonly SidebarSession[] = []
  /** Numbers each session list read. Answers can arrive out of order, so only a newer read may apply. */
  private latestSessionListRequest: number = 0
  private appliedSessionListRequest: number = 0
  private selectedSession: SidebarSession | null = null
  private sidebarErrorMessage: string | null = null
  private chatNotice: string | null = null
  private helperStatus: HelperStatus = 'connected'
  private pendingSelection: PendingSelection | null = null
  private showHidden: boolean = false
  private hiddenSessions: readonly LocalSessionSummary[] = []
  private isStartingSession: boolean = false
  /** Session keys with a send in flight. They disable Resume and Stop, not the composer (the composer guards its own sends). */
  private readonly sendingSessionIds: Set<string> = new Set()
  /** Session keys with a resume or stop in flight. They also lock the composer, because a send could start the host twice. */
  private readonly hostChangingSessionIds: Set<string> = new Set()
  /** Session keys this renderer asked to stop. Their stop is expected, so it shows no notice. */
  private readonly requestedStopSessionIds: Set<string> = new Set()
  private appliedComposerSignature: string | null = null
  private selectionVersion: number = 0
  /** Every live follow of the window (114 §5.3). It only asks each node's one helper for subscriptions. */
  private readonly followManager: SessionFollowManager
  private readonly tabStrip: SessionTabStrip
  private readonly tabOrder: TabOrderBook = new TabOrderBook()
  private readonly unread: UnreadTracker = new UnreadTracker()
  /** Root session key → the session id of its active tab. A root without an entry shows Main. Memory only. */
  private readonly activeTabByRootKey: Map<string, string> = new Map()
  /** Session key → revision of the page just read, for the follow that starts after it (113.a.2.1 §5.5). */
  private readonly readRevisionBySessionKey: Map<string, string> = new Map()
  /** Session keys whose history read is in flight. Their follow waits for the read, so it resumes from it. */
  private readonly readsInFlight: Set<string> = new Set()
  /** Session key → why its live updates stopped or never started. Shown while that tab is viewed. */
  private readonly followNoticeBySessionKey: Map<string, string> = new Map()
  /** Spawn chips of the viewed transcript by tool row key, refreshed before each chat render (114 §5.7). */
  private spawnChipsByRow: ReadonlyMap<string, readonly SpawnChip[]> = new Map()
  /** What the chat header showed at the last chat render, so a refresh re-renders only when it changed. */
  private renderedHeaderSignature: string | null = null
  private readonly unsubscribeBridgeListeners: (() => void)[] = []
  private refreshTimerId: number | null = null
  private readonly handleWindowFocus = (): void => void this.refreshSessions()
  /** The render instant of the sidebar's 40-day window (114.b.S2). */
  private readonly clock: () => number

  constructor({ bridge, root, settingsTimings, clock = Date.now }: DesktopAppOptions) {
    this.bridge = bridge
    this.root = root
    this.clock = clock
    this.followManager = new SessionFollowManager({ bridge })
    this.chatView = new ChatView({
      copyText: (input: { readonly text: string }): Promise<void> => bridge.copyText(input),
      toolRowSections: this.buildToolRowSections(),
      onOpenSessionTab: ({ sessionId }: { readonly sessionId: string }): void => void this.activateTab({ sessionId }),
      // 114.a.6: read at click time; the editor wiring is built below.
      editor: {
        openInEditor: (request) => this.editor.chatEditor.openInEditor(request),
        showNotice: (input) => this.editor.chatEditor.showNotice(input),
        readFileText: (input) => this.editor.chatEditor.readFileText(input)
      }
    })
    this.tabStrip = new SessionTabStrip({ onActivate: ({ sessionId }: { readonly sessionId: string }): void => void this.activateTab({ sessionId }) })
    this.helperBanner = new HelperBanner({ onReconnect: (): void => void this.reconnectHelper() })
    this.addNodePanel = new AddNodePanel({ onSubmit: (input: AddRemoteNodeInput): Promise<void> => this.addRemoteNode(input) })
    this.sessionSidebar = new SessionSidebar({
      onSelect: (session: SessionRef): void => void this.selectSession(session),
      onOpenAgents: (root: SessionRef): void => void this.openFirstAgent({ root }),
      onHide: (session: SessionRef): void => void this.hideSession(session),
      onRestoreHidden: ({ sessionId }: { readonly sessionId: string }): void => void this.restoreHiddenSession({ sessionId }),
      onToggleHidden: (): void => void this.toggleHiddenSessions(),
      onNewSession: (): void => void this.startNewSession(),
      onResizeEnd: ({ widthPx }: { readonly widthPx: number }): void => void this.saveSidebarWidth({ widthPx }),
      onOpenProviders: (): void => void this.providerSignIn.open(),
      onAddNode: (): void => this.addNodePanel.open(),
      onOpenSettings: (): void => void this.settingsView.open({ section: 'environment' }),
      onOpenUserSkills: (): void => void this.settingsView.open({ section: 'user_skills' }),
      onConnectNode: (input: RemoteNodeReferenceInput): void => void this.connectNode(input),
      onDisconnectNode: (input: RemoteNodeReferenceInput): void => void this.disconnectNode(input),
      onRemoveNode: (input: RemoteNodeReferenceInput): void => void this.removeNode(input)
    })
    this.chatActions = new ChatActions({
      onResume: (): void => void this.resumeSelectedSession(),
      onStop: (): void => void this.stopSelectedSession()
    })
    this.promptDispatcher = new PromptDispatcher({
      bridge,
      transcripts: this.transcripts,
      onTranscriptChange: (): void => this.renderChat()
    })
    this.composer = new Composer({
      root: this.chatView.composerRoot(),
      onSubmit: (submission: ComposerSubmission): Promise<void> => this.submitPrompt(submission),
      onAction: (): void => void this.showMainTab(),
      // 114.b.P
      slashCommands: buildComposerSlashCommands({
        bridge,
        selectedSession: (): SidebarSession | null => this.selectedSession,
        selectedModelName: (): string | null => this.selectedPendingSettings()?.choice.modelName ?? this.selectedSessionSettings()?.modelName ?? null,
        openSettingsPicker: ({ picker }: { readonly picker: SettingsChipName }): boolean => this.settingsChips.open({ name: picker })
      })
    })
    this.settingsChips = new SettingsChips({
      root: this.chatView.settingsRoot(),
      onChoose: (choice: SettingsChoice): void => void this.chooseSettings({ choice }),
      loadModels: () => this.bridge.listModels({ nodeId: this.selectedSession?.nodeId ?? LOCAL_NODE_ID })
    })
    this.settingsTracker = new SettingsChangeTracker({
      bridge,
      timings: settingsTimings,
      onChange: (pending: PendingSettingsChange | null): void => {
        this.pendingSettings = pending
        this.renderControls()
      },
      onSettled: (): Promise<void> => this.readSelectedSettings(),
      onNotice: (message: string): void => this.toast.show({ message })
    })
    this.providerSignIn = new ProviderSignInFlow({
      bridge,
      onChange: (view: ProviderSignInView): void => this.providerDialog.render(view)
    })
    this.providerDialog = new ProviderAuthenticationDialog({ flow: this.providerSignIn })
    this.editor = new EditorWiring({
      bridge,
      // The viewed tab, not the selected root: a sub-agent may run in another worktree (D9).
      viewedSession: (): SidebarSession | null => this.viewedSession(),
      nodeLabelOf: ({ nodeId }: { readonly nodeId: NodeId }): string => this.nodes.labelOf({ nodeId }) ?? 'this node',
      isNodeConnected: (input: NodeReferenceInput): boolean => this.canFollowOn(input),
      showNotice: ({ message }: { readonly message: string }): void => this.toast.show({ message })
    })
    this.settingsView = new SettingsView({ bridge })
  }

  start(): void {
    this.root.replaceChildren(
      this.helperBanner.element,
      buildElement({ tagName: 'div', className: 'app', children: [this.sessionSidebar.element, this.chatView.element, this.editor.element] }),
      this.toast.element,
      this.providerDialog.element,
      this.addNodePanel.element,
      this.settingsView.element
    )
    this.chatView.element.append(this.chatActions.element)
    this.chatView.tabsRoot().append(this.tabStrip.element)
    this.unsubscribeBridgeListeners.push(
      this.bridge.onHelperStatus((status: HelperStatus): void => this.receiveHelperStatus({ status })),
      this.bridge.onHostStopped((notice: HostStoppedNotice): void => this.handleHostStopped({ notice })),
      this.bridge.onProviderSignInUpdate((update: ProviderSignInUpdate): void => this.providerSignIn.receiveUpdate(update)),
      this.bridge.onNodeStatus((node: NodeView): void => this.receiveNodeStatus({ node }))
    )
    window.addEventListener('focus', this.handleWindowFocus)
    this.refreshTimerId = window.setInterval((): void => void this.refreshSessions(), SIDEBAR_REFRESH_INTERVAL_MS)
    this.renderAll()
    void this.restoreWorkspace()
  }

  /** Stops the timer, the focus listener and the bridge subscriptions. The app lives as long as the window; tests call this. */
  dispose(): void {
    if (this.refreshTimerId !== null) window.clearInterval(this.refreshTimerId)
    window.removeEventListener('focus', this.handleWindowFocus)
    this.followManager.releaseAll()
    this.settingsTracker.stopTracking()
    // Closing the flow cancels a sign-in still running in the helper (113.a.2.8 A10).
    void this.providerSignIn.close()
    this.chatView.dispose()
    this.editor.dispose()
    this.settingsView.dispose()
    for (const unsubscribe of this.unsubscribeBridgeListeners.splice(0)) unsubscribe()
  }

  /** Startup (113.a.2.3 §6.4): apply the saved width, then open the saved selection once the list is read. */
  private async restoreWorkspace(): Promise<void> {
    const preferences: DesktopPreferences = await this.loadPreferences()
    this.sessionSidebar.setWidthPx({ widthPx: preferences.sidebarWidthPx })
    if (preferences.selectedSessionId !== null) {
      this.pendingSelection = { nodeId: LOCAL_NODE_ID, sessionId: preferences.selectedSessionId, ifMissing: 'clear_saved' }
    }
    await this.restoreNodes()
    await this.refreshSessions()
  }

  private async loadPreferences(): Promise<DesktopPreferences> {
    try {
      return await this.bridge.getPreferences()
    } catch (error: unknown) {
      this.toast.show({ message: `Could not read saved preferences: ${describeError(error)}` })
      return DEFAULT_PREFERENCES
    }
  }

  /** The first node list. It replaces the roster; a failed read leaves the roster as it is. */
  private async restoreNodes(): Promise<void> {
    const nodes: readonly NodeView[] | null = await this.readNodeList()
    if (nodes !== null) this.nodes.replaceAll({ nodes })
  }

  private async refreshSessions(): Promise<void> {
    void this.updateNodeViewsFromList()
    this.latestSessionListRequest += 1
    const request: number = this.latestSessionListRequest
    let sessions: SidebarSession[]
    try {
      sessions = await this.bridge.listSessions()
    } catch (error: unknown) {
      if (!this.claimSessionListRequest({ request })) return
      this.sidebarErrorMessage = describeError(error)
      this.renderSidebar()
      this.renderControls()
      return
    }
    if (!this.claimSessionListRequest({ request })) return
    this.sessions = sessions
    this.sidebarErrorMessage = null
    if (this.showHidden) await this.refreshHiddenSessions()
    await this.settlePendingSelection()
    this.refreshSelectedSession()
    this.renderSidebar()
    // Rebuilding the chat drops the user's text selection, so it re-renders only when the header changed.
    if (this.viewedHeaderSignature() !== this.renderedHeaderSignature) this.renderChat()
    else this.renderTabs()
    this.renderControls()
    void this.readSelectedSettings()
    void this.reconcileFollows()
  }

  /** True when this read is newer than the last applied one. Applying it makes it the last applied read. */
  private claimSessionListRequest({ request }: { readonly request: number }): boolean {
    if (request <= this.appliedSessionListRequest) return false
    this.appliedSessionListRequest = request
    return true
  }

  /**
   * Reads the node list, numbered like the session list. A failed read gives null, so the roster keeps
   * its last list. A read that a newer status or removal overtook also gives null.
   */
  private async readNodeList(): Promise<readonly NodeView[] | null> {
    this.latestNodeListRequest += 1
    const request: number = this.latestNodeListRequest
    let nodes: readonly NodeView[]
    try {
      nodes = await this.bridge.listNodes()
    } catch {
      return null
    }
    return this.claimNodeListRequest({ request }) ? nodes : null
  }

  private claimNodeListRequest({ request }: { readonly request: number }): boolean {
    if (request <= this.appliedNodeListRequest) return false
    this.appliedNodeListRequest = request
    return true
  }

  /** A status event or a removal is newer than every node list read in flight, so those reads may no longer apply. */
  private discardPendingNodeReads(): void {
    this.latestNodeListRequest += 1
    this.appliedNodeListRequest = this.latestNodeListRequest
  }

  /** Each refresh applies the listed nodes, so a transition missed by an event still runs its follow work. */
  private async updateNodeViewsFromList(): Promise<void> {
    const nodes: readonly NodeView[] | null = await this.readNodeList()
    if (nodes === null) return
    for (const node of nodes) this.updateNodeView({ node })
    this.renderSidebar()
    this.renderControls()
  }

  private async refreshHiddenSessions(): Promise<void> {
    try {
      this.hiddenSessions = await this.bridge.listHiddenSessions()
    } catch (error: unknown) {
      this.sidebarErrorMessage = describeError(error)
    }
  }

  /** Copies the latest summary of the selected root. A root the list no longer shows keeps its last summary. */
  private refreshSelectedSession(): void {
    const previousSession: SidebarSession | null = this.selectedSession
    if (previousSession === null) return
    this.selectedSession =
      this.sessions.find((session: SidebarSession): boolean => isSameSessionRef({ left: session, right: previousSession })) ?? previousSession
  }

  /** The viewed tab: the selected root's active tab, or the root itself (Main). A tab the list no longer shows falls back to Main. */
  private viewedSession(): SidebarSession | null {
    const root: SidebarSession | null = this.selectedSession
    if (root === null) return null
    const activeSessionId: string | undefined = this.activeTabByRootKey.get(sessionKeyOf(root))
    if (activeSessionId === undefined || activeSessionId === root.sessionId) return root
    return (
      this.sessions.find((session: SidebarSession): boolean => session.nodeId === root.nodeId && session.sessionId === activeSessionId) ?? root
    )
  }

  /** True while a sub-agent tab, not Main, is viewed. */
  private isSubAgentTabViewed(): boolean {
    const viewed: SidebarSession | null = this.viewedSession()
    return viewed !== null && !isSameSessionRef({ left: viewed, right: this.selectedSession })
  }

  /** The fields the chat header shows for the viewed session. */
  private viewedHeaderSignature(): string | null {
    const viewed: SidebarSession | null = this.viewedSession()
    if (viewed === null) return null
    return JSON.stringify([sessionKeyOf(viewed), viewed.label, viewed.activity, viewed.projectPath, viewed.availability])
  }

  /** Opens the pending selection once the helper lists it. A saved selection the helper no longer lists is cleared. */
  private async settlePendingSelection(): Promise<void> {
    const pending: PendingSelection | null = this.pendingSelection
    if (pending === null) return
    const pendingRef: SessionRef = { nodeId: pending.nodeId, sessionId: pending.sessionId }
    const isListed: boolean = this.sessions.some((session: SidebarSession): boolean => isSameSessionRef({ left: session, right: pendingRef }))
    if (isListed) {
      void this.selectSession(pendingRef)
      return
    }
    if (pending.ifMissing === 'wait') return
    this.pendingSelection = null
    await this.saveSelection({ sessionId: null })
  }

  /**
   * Opens a session (a row, a restored preference, a deep link). Any session resolves to its root with that
   * session as the active tab (114 §5.6). Only a local root is saved (113.a.2.9 §7.5).
   */
  private async selectSession(ref: SessionRef): Promise<void> {
    // A user choice, or a settled restore, always wins over a pending selection.
    this.pendingSelection = null
    const resolved: ResolvedSelection | null = resolveSelection({ ref, sessions: this.sessions })
    if (resolved === null) return
    await this.openTab({ root: resolved.root, sessionId: resolved.activeSessionId })
  }

  /** The sidebar badge (114 §5.5): open the root with its first agent that is not stopped, else its first agent. */
  private async openFirstAgent({ root }: { readonly root: SessionRef }): Promise<void> {
    this.pendingSelection = null
    const rootSession: SidebarSession | undefined = this.sessions.find((session: SidebarSession): boolean =>
      isSameSessionRef({ left: session, right: root })
    )
    if (rootSession === undefined) return
    const firstAgent: SessionTab = firstAgentTabOf({ tabSet: this.tabSetOf({ root: rootSession }) })
    await this.openTab({ root: rootSession, sessionId: firstAgent.ref.sessionId })
  }

  /** A tab of the selected root was chosen: from the strip, a spawn chip or **Back to Main**. */
  private async activateTab({ sessionId }: { readonly sessionId: string }): Promise<void> {
    const root: SidebarSession | null = this.selectedSession
    if (root === null) return
    await this.openTab({ root, sessionId })
  }

  private async showMainTab(): Promise<void> {
    if (this.selectedSession !== null) await this.activateTab({ sessionId: this.selectedSession.sessionId })
  }

  /**
   * Makes a root selected and one of its tabs viewed. Re-opening the viewed tab does nothing while its live
   * updates run; otherwise the tab is read again and followed again.
   */
  private async openTab({ root, sessionId }: { readonly root: SidebarSession; readonly sessionId: string }): Promise<void> {
    const rootKey: string = sessionKeyOf(root)
    const isSameRoot: boolean = isSameSessionRef({ left: root, right: this.selectedSession })
    const isSameTab: boolean = isSameRoot && (this.activeTabByRootKey.get(rootKey) ?? root.sessionId) === sessionId
    this.selectedSession = root
    this.activeTabByRootKey.set(rootKey, sessionId)
    const viewed: SidebarSession = this.viewedSession() ?? root
    if (isSameTab && this.followManager.isFollowing(viewed)) return
    if (!isSameRoot) {
      void this.readSelectedSettings()
      if (isLocalSession({ session: root })) void this.saveSelection({ sessionId: root.sessionId })
    }
    await this.showViewedSession({ viewed })
  }

  /**
   * Shows the viewed tab. A tab that is followed already holds its transcript, so it only renders (a tab switch
   * reads nothing). Any other tab is read from sequence 0 and then followed.
   */
  private async showViewedSession({ viewed }: { readonly viewed: SidebarSession }): Promise<void> {
    this.selectionVersion += 1
    const version: number = this.selectionVersion
    if (this.followManager.isFollowing(viewed)) {
      this.chatNotice = null
      this.renderAll()
      await this.reconcileFollows()
      return
    }
    this.followManager.retry({ session: viewed })
    this.followNoticeBySessionKey.delete(sessionKeyOf(viewed))
    this.chatNotice = LOADING_NOTICE
    this.renderAll()
    await this.loadHistory({ session: viewed, version })
  }

  /**
   * Re-applies the session's history into its own transcript, then follows it. `applyPage` keeps pending
   * prompt bubbles, so a prompt sent before the read finished stays visible.
   */
  private async loadHistory({ session, version }: { readonly session: SessionRef; readonly version: number }): Promise<void> {
    const sessionKey: string = sessionKeyOf(session)
    this.readsInFlight.add(sessionKey)
    try {
      const page: HistoryPage = await this.bridge.readSessionHistory({
        sessionId: session.sessionId,
        nodeId: session.nodeId,
        afterSequence: 0
      })
      if (version !== this.selectionVersion) return
      const replacedPromptIds: string[] = this.transcripts.transcriptFor(session).applyPage(page)
      void this.promptDispatcher.settleReplacedPrompts({ session, clientMessageIds: replacedPromptIds })
      this.readRevisionBySessionKey.set(sessionKey, page.revision)
      this.chatNotice = null
      this.renderChat()
    } catch (error: unknown) {
      if (version !== this.selectionVersion) return
      this.chatNotice = `Could not read this session: ${describeError(error)}`
      this.renderChat()
      return
    } finally {
      this.readsInFlight.delete(sessionKey)
    }
    await this.reconcileFollows()
  }

  /**
   * Follows the planned tabs of the selected root (114 §5.3). A refusal for the node's cap lowers its budget,
   * so the plan is made again under the lower budget at once rather than at the next refresh.
   */
  private async reconcileFollows(): Promise<void> {
    for (let attempt: number = 0; attempt <= MAX_CONCURRENT_FOLLOWS; attempt += 1) {
      const outcome: ReconcileOutcome = await this.followManager.reconcile({
        follow: this.desiredFollows(),
        resumeFrom: (session: SessionRef): FollowPosition => this.followPositionOf({ session }),
        onUpdate: (update: FollowedUpdate): void => this.applyFollowUpdate(update),
        onFailure: ({ session, message }: { readonly session: SessionRef; readonly message: string }): void =>
          this.showFollowNotice({ session, notice: `Live updates unavailable: ${message}` })
      })
      if (!outcome.budgetLowered) return
    }
  }

  /**
   * The sessions to follow now: the plan for the selected root's tabs, without a tab whose read is still in
   * flight (it follows once the read applied). None while the root's node cannot serve follows.
   */
  private desiredFollows(): SessionRef[] {
    const root: SidebarSession | null = this.selectedSession
    const viewed: SidebarSession | null = this.viewedSession()
    if (root === null || viewed === null || !this.canFollowOn({ nodeId: root.nodeId })) return []
    const plan: TabFollowPlan = planTabFollows({
      tabSet: this.tabSetOf({ root }),
      activeSessionId: viewed.sessionId,
      currentlyFollowed: this.followManager.followedSessions(),
      budget: this.followManager.budgetFor({ nodeId: root.nodeId })
    })
    return plan.desired.filter((session: SessionRef): boolean => !this.readsInFlight.has(sessionKeyOf(session)))
  }

  /** The local helper serves follows while it is connected; a remote node while it is connected. */
  private canFollowOn({ nodeId }: NodeReferenceInput): boolean {
    if (nodeId === LOCAL_NODE_ID) return this.helperStatus === 'connected'
    return this.nodes.stateOf({ nodeId }) === 'connected'
  }

  /** A follow resumes after the last applied sequence; right after a read it also carries that page's revision. */
  private followPositionOf({ session }: { readonly session: SessionRef }): FollowPosition {
    const sessionKey: string = sessionKeyOf(session)
    const revision: string | undefined = this.readRevisionBySessionKey.get(sessionKey)
    this.readRevisionBySessionKey.delete(sessionKey)
    return { afterSequence: this.transcripts.transcriptFor(session).lastAppliedSequence, revision }
  }

  /**
   * Applies one follow update to its session's transcript. Only the viewed session re-renders the chat; a
   * background tab only redraws the strip, for its status and unread dot (114 §5.3 rule 4).
   */
  private applyFollowUpdate({ session, update }: FollowedUpdate): void {
    const transcript: ChatTranscript = this.transcripts.transcriptFor(session)
    switch (update.kind) {
      case 'history_events':
        if (update.page !== null) {
          const replacedPromptIds: string[] = transcript.appendEvents(update.page.events)
          void this.promptDispatcher.settleReplacedPrompts({ session, clientMessageIds: replacedPromptIds })
          this.reportAgentFileChanges({ session, paths: transcript.takeChangedFilePaths() })
        }
        break
      case 'history_reset':
        if (update.page !== null) {
          const replacedPromptIds: string[] = transcript.applyPage(update.page)
          void this.promptDispatcher.settleReplacedPrompts({ session, clientMessageIds: replacedPromptIds })
        }
        break
      case 'follow_failed':
        // The manager already ended this follow: the helper ends a failed subscription.
        this.showFollowNotice({
          session,
          notice: `Live updates stopped: ${update.error?.message ?? 'unknown error'}. Select the session again to retry.`
        })
        return
    }
    this.renderSessionChange({ session })
  }

  /** 114.a.6: the agent changed files in a session's worktree; the editor checks its open files at once. */
  private reportAgentFileChanges({ session, paths }: { readonly session: SessionRef; readonly paths: readonly string[] }): void {
    const listed: SidebarSession | undefined = this.sessions.find((candidate: SidebarSession): boolean => isSameSessionRef({ left: candidate, right: session }))
    if (paths.length > 0 && listed !== undefined) this.editor.agentChangedFiles({ session: listed })
  }

  private showFollowNotice({ session, notice }: { readonly session: SessionRef; readonly notice: string }): void {
    this.followNoticeBySessionKey.set(sessionKeyOf(session), notice)
    this.renderSessionChange({ session })
  }

  /** Re-renders the chat when the session is viewed, else only the tab strip. */
  private renderSessionChange({ session }: { readonly session: SessionRef }): void {
    if (isSameSessionRef({ left: session, right: this.viewedSession() })) this.renderChat()
    else this.renderTabs()
  }

  private receiveHelperStatus({ status }: { readonly status: HelperStatus }): void {
    this.helperStatus = status
    this.editor.nodeConnectivityChanged()
    if (status === 'offline') {
      // The local helper's subscriptions die with it. A remote follow runs on its own node, so it stays.
      this.followManager.releaseNode({ nodeId: LOCAL_NODE_ID })
      this.helperBanner.showOffline()
      this.renderControls()
      return
    }
    this.helperBanner.hide()
    void this.recoverAfterHelperReturns()
    this.renderControls()
  }

  /**
   * Runs once the local helper is back: refresh the list, re-follow a local session from the last
   * sequence, then ask the helper about every local prompt whose outcome was unknown (113.a.2.2 §5.6 rule 6).
   */
  private async recoverAfterHelperReturns(): Promise<void> {
    await this.refreshSessions()
    if (isLocalSession({ session: this.selectedSession })) await this.reconcileFollows()
    await this.promptDispatcher.reconcileUnknownPrompts({ nodeId: LOCAL_NODE_ID })
  }

  /**
   * Asks main to restart the helper. Main then publishes `connected`, and that status runs the recovery,
   * so a reconnect recovers once.
   */
  private async reconnectHelper(): Promise<void> {
    this.helperBanner.showReconnecting()
    try {
      await this.bridge.reconnect()
    } catch (error: unknown) {
      this.helperBanner.showReconnectFailure({ message: describeError(error) })
    }
  }

  /**
   * A node status from main (113.a.2.9 §7.4). The roster keeps every node, the local one included. The local
   * node's recovery belongs to the helper status, so a remote node's transition runs its own follow work.
   */
  private receiveNodeStatus({ node }: { readonly node: NodeView }): void {
    this.discardPendingNodeReads()
    this.updateNodeView({ node })
    this.editor.nodeConnectivityChanged()
    void this.refreshSessions()
    this.renderSidebar()
    this.renderControls()
  }

  /** Stores a node view and runs the work its transition calls for: release the follow on a drop, follow and settle on a return. */
  private updateNodeView({ node }: { readonly node: NodeView }): void {
    const transition: NodeTransition = this.nodes.recordNodeView({ node })
    if (node.nodeId === LOCAL_NODE_ID) return
    if (transition.leftConnected) this.followManager.releaseNode({ nodeId: node.nodeId })
    if (transition.becameConnected) void this.recoverRemoteNode({ nodeId: node.nodeId })
  }

  /** A remote node came back: follow the selected session when it is on that node, then settle that node's unknown prompts. */
  private async recoverRemoteNode({ nodeId }: NodeReferenceInput): Promise<void> {
    if (this.isSelectedOnNode({ nodeId })) await this.reconcileFollows()
    await this.promptDispatcher.reconcileUnknownPrompts({ nodeId })
  }

  private isSelectedOnNode({ nodeId }: NodeReferenceInput): boolean {
    return this.selectedSession?.nodeId === nodeId
  }

  private handleHostStopped({ notice }: { readonly notice: HostStoppedNotice }): void {
    // Hosts run on this computer, so a stop notice always names a local session.
    const localRef: SessionRef = { nodeId: LOCAL_NODE_ID, sessionId: notice.sessionId }
    const requestedStopKey: string = sessionKeyOf(localRef)
    const wasStopRequested: boolean = this.requestedStopSessionIds.has(requestedStopKey)
    this.requestedStopSessionIds.delete(requestedStopKey)
    const isRequestedStop: boolean = wasStopRequested || notice.reason === SHUTDOWN_REQUESTED_REASON
    if (!isRequestedStop && isSameSessionRef({ left: localRef, right: this.selectedSession })) {
      this.chatNotice = STOPPED_UNEXPECTEDLY_NOTICE
      this.renderChat()
    }
    void this.refreshSessions()
  }

  /** **Hide** (113.a.2.3 §6.4). The helper refuses a running session, and the reason shows as a toast. Local rows only. */
  private async hideSession(session: SessionRef): Promise<void> {
    try {
      await this.bridge.hideSession({ sessionId: session.sessionId, nodeId: session.nodeId })
    } catch (error: unknown) {
      this.toast.show({ message: `Could not hide session: ${describeError(error)}` })
      await this.refreshSessions()
      return
    }
    if (isSameSessionRef({ left: session, right: this.selectedSession })) await this.clearSelection()
    await this.refreshSessions()
  }

  private async restoreHiddenSession({ sessionId }: { readonly sessionId: string }): Promise<void> {
    try {
      await this.bridge.unhideSession({ sessionId, nodeId: LOCAL_NODE_ID })
    } catch (error: unknown) {
      this.toast.show({ message: `Could not restore session: ${describeError(error)}` })
      return
    }
    await this.refreshSessions()
  }

  private async toggleHiddenSessions(): Promise<void> {
    this.showHidden = !this.showHidden
    if (this.showHidden) await this.refreshHiddenSessions()
    this.renderSidebar()
  }

  /** Clears the selection. Only a local selection is saved as cleared: the saved value names local sessions (113.a.2.9 §7.5). */
  private async clearSelection(): Promise<void> {
    const wasLocal: boolean = isLocalSession({ session: this.selectedSession })
    this.followManager.releaseAll()
    this.selectionVersion += 1
    this.selectedSession = null
    this.chatNotice = null
    this.renderAll()
    if (wasLocal) await this.saveSelection({ sessionId: null })
  }

  private async saveSelection({ sessionId }: { readonly sessionId: string | null }): Promise<void> {
    try {
      await this.bridge.savePreferences({ selectedSessionId: sessionId })
    } catch (error: unknown) {
      this.toast.show({ message: `Could not save the selected session: ${describeError(error)}` })
    }
  }

  private async saveSidebarWidth({ widthPx }: { readonly widthPx: number }): Promise<void> {
    try {
      await this.bridge.savePreferences({ sidebarWidthPx: widthPx })
    } catch (error: unknown) {
      this.toast.show({ message: `Could not save the sidebar width: ${describeError(error)}` })
    }
  }

  /**
   * Composer submit (113.a.2.2 §5.6). The composer does not catch rejections, so this method does.
   * A throw here means the outcome is unknown, so the draft is not restored.
   */
  private async submitPrompt(submission: ComposerSubmission): Promise<void> {
    const interpretation: CommandLineInterpretation = interpretCommandLine({ text: submission.text })
    if (interpretation.kind === 'window-command') {
      await this.runWindowCommand({ action: interpretation.action })
      return
    }
    const session: SidebarSession | null = this.selectedSession
    if (session === null) {
      this.composer.restoreDraft({ text: submission.text })
      return
    }
    try {
      const outcome: PromptDispatchOutcome = await this.runWhileBusy({
        inFlight: this.sendingSessionIds,
        session,
        action: (): Promise<PromptDispatchOutcome> => this.promptDispatcher.send({ session, submission })
      })
      if (outcome.kind === 'delivered') this.clearStoppedNotice()
      this.restoreDraftIfNotSent({ session, submission, outcome })
    } catch (error: unknown) {
      this.toast.show({ message: `Could not send the prompt: ${describeError(error)}` })
    }
  }

  /** A window command (113.a.2.6 §6.1) reuses the actions behind the sidebar and header buttons. It sends nothing. */
  private async runWindowCommand({ action }: { readonly action: WindowCommandAction }): Promise<void> {
    switch (action.kind) {
      case 'clear-chat':
        this.clearSelectedChat()
        return
      case 'new-session':
        await this.startNewSession()
        return
      case 'stop-session':
        await this.stopSelectedSession()
        return
      case 'notice':
        this.toast.show({ message: action.message })
        return
      case 'open-authentication':
        await this.providerSignIn.open()
        return
      case 'open-editor':
        await this.editor.open({ request: action.request })
        return
    }
  }

  /** `/clear` hides what the viewed chat shows. History is untouched, and a reload shows it all again. */
  private clearSelectedChat(): void {
    const viewed: SidebarSession | null = this.viewedSession()
    if (viewed === null) return
    this.transcripts.transcriptFor(viewed).clearView()
    this.renderChat()
  }

  /** Puts the draft back only when no prompt row was written. A failure away from its session shows as a toast. */
  private restoreDraftIfNotSent({
    session,
    submission,
    outcome
  }: {
    readonly session: SidebarSession
    readonly submission: ComposerSubmission
    readonly outcome: PromptDispatchOutcome
  }): void {
    if (outcome.kind === 'delivered' || outcome.kind === 'unknown') return
    const isStillSelected: boolean = isSameSessionRef({ left: session, right: this.selectedSession })
    if (isStillSelected) this.composer.restoreDraft({ text: submission.text })
    // A failed prompt in the open chat already shows its reason on the bubble, so no toast.
    const isShownOnBubble: boolean = isStillSelected && outcome.kind === 'failed'
    if (!isShownOnBubble) this.toast.show({ message: outcome.message })
  }

  private async resumeSelectedSession(): Promise<void> {
    const session: SidebarSession | null = this.selectedSession
    if (session === null) return
    await this.resumeSession({ session })
  }

  /** The existing Resume flow. Returns the host's answer, or null when the call itself failed (the toast says why). */
  private async resumeSession({ session }: { readonly session: SidebarSession }): Promise<HostStartResult | null> {
    try {
      const result: HostStartResult = await this.runWhileBusy({
        inFlight: this.hostChangingSessionIds,
        session,
        action: (): Promise<HostStartResult> => this.bridge.resumeSession({ sessionId: session.sessionId, nodeId: session.nodeId })
      })
      await this.reportHostStart({ result })
      return result
    } catch (error: unknown) {
      this.toast.show({ message: `Could not resume the session: ${describeError(error)}` })
      return null
    }
  }

  /**
   * A chip choice (113.a.2.5 §6.1). A live session takes the request at once. A stopped local session is
   * resumed first, and only a `ready` host receives the request. A headless session cannot change. A remote
   * session that is stopped, or whose node is not connected, never gets here: its chips are disabled.
   * A choice made while the session's host is starting or stopping is dropped, because a second
   * resume could start the host twice (the composer is locked for the same reason).
   */
  private async chooseSettings({ choice }: { readonly choice: SettingsChoice }): Promise<void> {
    const session: SidebarSession | null = this.selectedSession
    if (session === null || session.availability === 'headless') return
    if (this.isInFlight({ inFlight: this.hostChangingSessionIds, session })) return
    if (session.availability === 'stopped') {
      const result: HostStartResult | null = await this.resumeSession({ session })
      if (result?.outcome !== 'ready') return
    }
    await this.settingsTracker.request({ session, choice })
  }

  /**
   * Reads the settings of the selected session. Each read is numbered and only a newer answer applies,
   * so an older answer cannot replace a newer one. A failed read keeps the last settings: the next
   * refresh reads again, and a toast every few seconds would only be noise.
   */
  private async readSelectedSettings(): Promise<void> {
    const session: SidebarSession | null = this.selectedSession
    if (session === null) return
    this.latestSettingsRead += 1
    const read: number = this.latestSettingsRead
    let settings: SessionSettings
    try {
      settings = await this.bridge.getSessionSettings({ sessionId: session.sessionId, nodeId: session.nodeId })
    } catch {
      return
    }
    if (read <= this.appliedSettingsRead || !isSameSessionRef({ left: session, right: this.selectedSession })) return
    this.appliedSettingsRead = read
    this.sessionSettings = { session, settings }
    this.settingsTracker.reconcile({ session, settings })
    this.renderControls()
  }

  private async reportHostStart({ result }: { readonly result: HostStartResult }): Promise<void> {
    if (result.outcome === 'failed') this.toast.show({ message: result.message })
    if (result.outcome === 'ready') this.clearStoppedNotice()
    await this.refreshSessions()
  }

  private async stopSelectedSession(): Promise<void> {
    const session: SidebarSession | null = this.selectedSession
    if (session === null || !session.hostedByThisDesktop) return
    this.requestedStopSessionIds.add(sessionKeyOf(session))
    try {
      await this.runWhileBusy({
        inFlight: this.hostChangingSessionIds,
        session,
        action: (): Promise<void> => this.bridge.stopSession({ sessionId: session.sessionId, nodeId: session.nodeId })
      })
    } catch (error: unknown) {
      this.toast.show({ message: `Could not stop the session: ${describeError(error)}` })
    } finally {
      // Main sends no notice for a requested stop, so the marker must not outlive the stop. Otherwise
      // a later crash of a resumed session would be taken for an expected stop.
      this.requestedStopSessionIds.delete(sessionKeyOf(session))
    }
    await this.refreshSessions()
  }

  /** **New session** (113.a.2.4 §6.5). The folder picker is opened by main; `cancelled` does nothing. */
  private async startNewSession(): Promise<void> {
    if (this.isStartingSession) return
    this.isStartingSession = true
    this.renderSidebar()
    try {
      const result: HostStartResult = await this.bridge.startSession()
      await this.openStartedSession({ result })
    } catch (error: unknown) {
      this.toast.show({ message: `Could not start a session: ${describeError(error)}` })
    } finally {
      this.isStartingSession = false
      this.renderSidebar()
    }
  }

  private async openStartedSession({ result }: { readonly result: HostStartResult }): Promise<void> {
    switch (result.outcome) {
      case 'cancelled':
        return
      case 'failed':
        this.toast.show({ message: result.message })
        return
      case 'ready':
      case 'owned_elsewhere':
        this.pendingSelection = { nodeId: LOCAL_NODE_ID, sessionId: result.sessionId, ifMissing: 'wait' }
        await this.refreshSessions()
        this.composer.focus()
        return
    }
  }

  /**
   * Runs one operation for a session and marks the session busy while it runs. Busy state is kept per
   * session reference, so a slow resume elsewhere does not lock the session the user is looking at.
   */
  private async runWhileBusy<TResult>({
    inFlight,
    session,
    action
  }: {
    readonly inFlight: Set<string>
    readonly session: SessionRef
    readonly action: () => Promise<TResult>
  }): Promise<TResult> {
    const key: string = sessionKeyOf(session)
    inFlight.add(key)
    this.renderAll()
    try {
      return await action()
    } finally {
      inFlight.delete(key)
      this.renderAll()
    }
  }

  /** True while an operation of the given set runs for the session. */
  private isInFlight({ inFlight, session }: { readonly inFlight: ReadonlySet<string>; readonly session: SessionRef | null }): boolean {
    return session !== null && inFlight.has(sessionKeyOf(session))
  }

  /**
   * Adds a remote node from the panel (113.a.2.9 §7.2). A refusal rejects, so the panel shows it and stays open.
   * The new node is connecting; its sessions arrive with the status events and the list refresh.
   */
  private async addRemoteNode(input: AddRemoteNodeInput): Promise<void> {
    const node: NodeView = await this.bridge.addRemoteNode(input)
    this.discardPendingNodeReads()
    this.updateNodeView({ node })
    this.renderSidebar()
  }

  /** The node actions of §7.1. Each one is reported to the user when it fails; the node's status event shows the result. */
  private async connectNode({ nodeId }: RemoteNodeReferenceInput): Promise<void> {
    try {
      await this.bridge.connectRemoteNode({ nodeId })
    } catch (error: unknown) {
      this.toast.show({ message: `Could not connect the node: ${describeError(error)}` })
    }
  }

  private async disconnectNode({ nodeId }: RemoteNodeReferenceInput): Promise<void> {
    try {
      await this.bridge.disconnectRemoteNode({ nodeId })
    } catch (error: unknown) {
      this.toast.show({ message: `Could not disconnect the node: ${describeError(error)}` })
    }
  }

  /** Removing a node drops it from the roster and clears a selection on it. Nothing on the node changes. */
  private async removeNode({ nodeId }: RemoteNodeReferenceInput): Promise<void> {
    try {
      await this.bridge.removeRemoteNode({ nodeId })
    } catch (error: unknown) {
      this.toast.show({ message: `Could not remove the node: ${describeError(error)}` })
      return
    }
    this.discardPendingNodeReads()
    this.nodes.remove({ nodeId })
    if (this.selectedSession?.nodeId === nodeId) await this.clearSelection()
    this.renderSidebar()
    await this.refreshSessions()
  }

  private clearStoppedNotice(): void {
    if (this.chatNotice !== STOPPED_UNEXPECTEDLY_NOTICE) return
    this.chatNotice = null
    this.renderChat()
  }

  private renderAll(): void {
    this.renderSidebar()
    this.renderChat()
    this.renderControls()
  }

  private renderSidebar(): void {
    this.sessionSidebar.render({
      nodes: this.nodes.list(),
      sessions: this.sessions,
      selectedSession: this.selectedSession,
      errorMessage: this.sidebarErrorMessage,
      isStartingSession: this.isStartingSession,
      showHidden: this.showHidden,
      hiddenSessions: this.hiddenSessions,
      nowMs: this.clock()
    })
  }

  /** Renders the viewed tab's transcript and the tab strip. */
  private renderChat(): void {
    const viewed: SidebarSession | null = this.viewedSession()
    const transcript: ChatTranscript | null = viewed === null ? null : this.transcripts.transcriptFor(viewed)
    const entries: readonly ChatEntry[] = transcript === null ? [] : transcript.entries()
    this.spawnChipsByRow =
      viewed === null ? new Map() : spawnChipsByRowKey({ entries, sessions: this.sessions, main: viewed, statusOf: this.tabStatusRule() })
    const notice: string | null = this.chatNotice ?? (viewed === null ? null : (this.followNoticeBySessionKey.get(sessionKeyOf(viewed)) ?? null))
    this.renderedHeaderSignature = this.viewedHeaderSignature()
    this.chatView.render({ session: viewed, entries, notice })
    this.renderTabs()
    // Drafts and settings lines belong to the root, whose composer and chips they answer; a sub-agent has neither.
    if (this.isSubAgentTabViewed()) return
    // A command such as `/queue edit 1` hands a prompt back; only the window that sent it gets the draft.
    for (const draft of transcript?.takeDraftRestorations() ?? []) this.composer.restoreDraft({ text: draft })
    // The settings line is the owner's proof that a requested change applied (113.a.2.7 §4).
    for (const line of transcript?.takeSettingsLines() ?? []) this.acknowledgeSettingsLine({ line })
  }

  /** Draws the tab strip of the selected root. The viewed tab is always seen, so it never shows the unread dot. */
  private renderTabs(): void {
    const root: SidebarSession | null = this.selectedSession
    const viewed: SidebarSession | null = this.viewedSession()
    if (root === null || viewed === null) {
      this.tabStrip.render({ rows: null, allTabs: [] })
      return
    }
    this.unread.markSeen({ sessionKey: sessionKeyOf(viewed), marker: this.activityMarkerOf({ session: viewed }) })
    const tabSet: SessionTabSet = this.tabSetOf({ root })
    this.tabStrip.render({
      rows: layoutTabRows({ tabSet, activeSessionId: viewed.sessionId }),
      allTabs: [tabSet.main, ...tabSet.descendants]
    })
  }

  /** The tabs of one root, with status from the list and the transcript, and unread from the tracker. */
  private tabSetOf({ root }: { readonly root: SidebarSession }): SessionTabSet {
    const viewed: SidebarSession | null = this.viewedSession()
    return buildSessionTabSet({
      root,
      sessions: this.sessions,
      statusOf: this.tabStatusRule(),
      unreadOf: ({ session }: { readonly session: SidebarSession }): boolean =>
        this.unread.hasUnread({
          sessionKey: sessionKeyOf(session),
          marker: this.activityMarkerOf({ session }),
          isActive: isSameSessionRef({ left: session, right: viewed })
        }),
      tabOrder: this.tabOrder
    })
  }

  /** A tab's status: the list's availability and activity, and the last turn of a loaded transcript (decision D8). */
  private tabStatusRule(): (input: { readonly session: SidebarSession }) => TabStatus {
    return ({ session }: { readonly session: SidebarSession }): TabStatus =>
      tabStatusOf({ session, lastTurnState: lastTurnStateOf({ entries: this.transcripts.transcriptFor(session).entries() }) })
  }

  /** How far a tab has got: its transcript's sequence while followed, else the list's `updatedAt` (114 §5.4). */
  private activityMarkerOf({ session }: { readonly session: SidebarSession }): TabActivityMarker {
    const sequence: number | null = this.followManager.isFollowing(session) ? this.transcripts.transcriptFor(session).lastAppliedSequence : null
    return { sequence, updatedAt: session.updatedAt }
  }

  /** The chat's tool-row sections plus the spawn chips, which read the app's session list (114 §5.7). */
  private buildToolRowSections(): ToolRowSections {
    const sections: ToolRowSections = createChatToolRowSections({ worktreePathOf: (): string | null => this.viewedSession()?.projectPath ?? null })
    sections.register({
      section: createSpawnChipsSection({
        source: { chipsFor: ({ row }: { readonly row: ToolChatRow }): readonly SpawnChip[] => this.spawnChipsByRow.get(row.key) ?? [] }
      })
    })
    return sections
  }

  private acknowledgeSettingsLine({ line }: { readonly line: SettingsLineChatEntry }): void {
    const session: SidebarSession | null = this.selectedSession
    if (session === null) return
    void this.settingsTracker.acknowledgeSettingsLine({
      session,
      line,
      onApplied: (): Promise<void> => this.readSelectedSettings()
    })
  }

  /** The composer and the header actions follow the selected session's state and the helper status. */
  private renderControls(): void {
    const session: SidebarSession | null = this.selectedSession
    const isHostChanging: boolean = this.isInFlight({ inFlight: this.hostChangingSessionIds, session })
    const isSending: boolean = this.isInFlight({ inFlight: this.sendingSessionIds, session })
    this.applyComposerAvailability({ isHostChanging })
    this.chatActions.render({ state: { session, isBusy: isHostChanging || isSending, isSubAgentTab: this.isSubAgentTabViewed() } })
    this.applySettingsChips()
  }

  /** Sends the chips their state only when it changed, so an open menu is not rebuilt by every refresh. */
  private applySettingsChips(): void {
    const session: SidebarSession | null = this.selectedSession
    this.chatView.settingsRoot().hidden = session === null
    if (session === null) return
    const settings: SessionSettings | null = this.selectedSessionSettings()
    const pending: PendingSettingsChange | null = this.selectedPendingSettings()
    const state: SettingsChipsState = {
      settings,
      pending,
      canChange: settings?.canChange ?? false,
      availability: session.availability,
      // In a sub-agent tab the chips stay the root's, read-only, like the composer (114 §5.6).
      readOnlyReason: this.isSubAgentTabViewed()
        ? SUB_AGENT_READ_ONLY_REASON
        : remoteReadOnlyReasonOf({ session, nodeState: this.nodes.stateOf({ nodeId: session.nodeId }) })
    }
    const signature: string = JSON.stringify({ session: sessionKeyOf(session), state })
    if (signature === this.appliedSettingsChipsSignature) return
    this.appliedSettingsChipsSignature = signature
    this.settingsChips.update(state)
  }

  /** The last settings read, while its session is still the selected one. */
  private selectedSessionSettings(): SessionSettings | null {
    const session: SidebarSession | null = this.selectedSession
    if (this.sessionSettings === null || !isSameSessionRef({ left: this.sessionSettings.session, right: session })) return null
    return this.sessionSettings.settings
  }

  /** The requested settings change, while its session is still the selected one. */
  private selectedPendingSettings(): PendingSettingsChange | null {
    const session: SidebarSession | null = this.selectedSession
    if (this.pendingSettings === null || !isSameSessionRef({ left: this.pendingSettings.session, right: session })) return null
    return this.pendingSettings
  }

  /** Sends the composer its availability only when it changed, so typing is not reset by a refresh. */
  private applyComposerAvailability({ isHostChanging }: { readonly isHostChanging: boolean }): void {
    const availability: ComposerAvailability = composerAvailabilityFor({
      session: this.selectedSession,
      helperStatus: this.helperStatus,
      nodeState: this.nodes.stateOf({ nodeId: this.selectedSession?.nodeId ?? LOCAL_NODE_ID }),
      isBusy: isHostChanging,
      isSubAgentTab: this.isSubAgentTabViewed()
    })
    const signature: string = JSON.stringify(availability)
    if (signature === this.appliedComposerSignature) return
    this.appliedComposerSignature = signature
    this.composer.update(availability)
  }
}

/** True when the reference names a session on this computer. */
function isLocalSession({ session }: { readonly session: SessionRef | null }): boolean {
  return session !== null && session.nodeId === LOCAL_NODE_ID
}
