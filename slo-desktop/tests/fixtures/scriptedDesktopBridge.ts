import { createHash } from 'node:crypto'
import {
  DesktopBridgeError,
  LOCAL_NODE_ID,
  type AddRemoteNodeInput,
  type CopyTextInput,
  type DesktopPreferences,
  type FollowSessionHistoryInput,
  type GetPromptReceiptInput,
  type GetSettingsReceiptInput,
  type HelperStatus,
  type HistoryEventView,
  type HistoryFollowUpdate,
  type HistoryPage,
  type HostStartResult,
  type HostStoppedNotice,
  type LocalSessionSummary,
  type ModelOption,
  type NodeId,
  type NodeView,
  type PreferencesUpdate,
  type ProviderAuthentication,
  type ProviderId,
  type ProviderSignInReferenceInput,
  type ProviderSignInUpdate,
  type PromptReceipt,
  type RemoteNodeReferenceInput,
  type SessionRole,
  type RequestSessionSettingsInput,
  type SendPromptInput,
  type SessionActivity,
  type SessionAvailability,
  type SessionReferenceInput,
  type SessionSettings,
  type SettingsReceipt,
  type SidebarSession,
  type SloDesktopBridge,
  type StartProviderSignInInput,
  type SubmitAuthorizationResponseInput,
  type StatWorkspacePathsInput,
  type WorkspaceDirectoryInput,
  type WorkspaceDirectoryListing,
  type WorkspaceEntry,
  type WorkspaceFile,
  type WorkspaceFileIndex,
  type WorkspacePathInput,
  type WorkspaceStatItem,
  type FileVersion,
  type WriteWorkspaceFileInput,
  type WorkspaceHeadText,
  type SlashCommand,
  type WorkspaceChangedFile,
  type WorkspaceGitStatus,
  // 114.b.S
  type CreateUserSkillInput,
  type RevealSloSettingInput,
  type SaveSloSettingsInput,
  type SettingsNodeInput,
  type SloSetting,
  type SloSettingsView,
  type StatUserSkillPathsInput,
  type UserSkillCreated,
  type UserSkillDirectoryInput,
  type UserSkillList,
  type UserSkillPathInput,
  type UserSkillSummary,
  type WriteUserSkillFileInput,
  // 114.b.S2
  SloInstructionPathSchema,
  type SloInstructionList,
  type SloInstructionPathInput,
  type StatSloInstructionPathsInput,
  type WriteSloInstructionFileInput
} from '../../src/shared/contract'
import { DesktopApp } from '../../src/renderer/src/app/desktopApp'

/**
 * A scripted `SloDesktopBridge` for renderer tests. It is the process boundary the renderer talks
 * across, so it is the one place a scripted double belongs. Every call is recorded in order, and
 * each answer comes from `script`, which a test may change between steps.
 */

export interface BridgeCall {
  readonly method: keyof SloDesktopBridge
  readonly input: unknown
}

export interface BridgeScript {
  sessions: SidebarSession[]
  hiddenSessions: LocalSessionSummary[]
  preferences: DesktopPreferences
  hideSession: (input: SessionReferenceInput) => Promise<void>
  /** What `unhideSession` does. Defaults to taking the session out of `hiddenSessions`, as the catalog does. */
  unhideSession: (input: SessionReferenceInput) => Promise<void>
  startSession: () => Promise<HostStartResult>
  resumeSession: (input: SessionReferenceInput) => Promise<HostStartResult>
  sendPrompt: (input: SendPromptInput) => Promise<PromptReceipt>
  getPromptReceipt: (input: GetPromptReceiptInput) => Promise<PromptReceipt>
  stopSession: (input: SessionReferenceInput) => Promise<void>
  /** Models the helper lists as signed in. */
  models: ModelOption[]
  getSessionSettings: (input: SessionReferenceInput) => Promise<SessionSettings>
  requestSessionSettings: (input: RequestSessionSettingsInput) => Promise<SettingsReceipt>
  /** Defaults to `applied` for any request this bridge accepted. */
  getSettingsReceipt: (input: GetSettingsReceiptInput) => Promise<SettingsReceipt>
  /** What `copyText` does. Defaults to resolving. */
  copyText: (input: CopyTextInput) => Promise<void>
  /** What `reconnect` does. `main` publishes `connected` before the invoke resolves, so a script does the same. */
  reconnect: () => Promise<void>
  /** Nodes `listNodes` returns. Defaults to the local node, connected. */
  nodes: NodeView[]
  addRemoteNode: (input: AddRemoteNodeInput) => Promise<NodeView>
  removeRemoteNode: (input: RemoteNodeReferenceInput) => Promise<void>
  connectRemoteNode: (input: RemoteNodeReferenceInput) => Promise<void>
  disconnectRemoteNode: (input: RemoteNodeReferenceInput) => Promise<void>
  /** Rows `listProviderAuthentications` returns. Defaults to the four providers, all signed out. */
  providerAuthentications: ProviderAuthentication[]
  /** What `listProviderAuthentications` does. Defaults to resolving with `providerAuthentications`. */
  listProviderAuthentications: () => Promise<ProviderAuthentication[]>
  /** What `startProviderSignIn` does. Defaults to resolving: the helper answers at once, updates follow by `emitProviderSignInUpdate`. */
  startProviderSignIn: (input: StartProviderSignInInput) => Promise<void>
  submitAuthorizationResponse: (input: SubmitAuthorizationResponseInput) => Promise<void>
  cancelProviderSignIn: (input: ProviderSignInReferenceInput) => Promise<void>
  openAuthorizationPage: (input: ProviderSignInReferenceInput) => Promise<void>
  copyAuthorizationLink: (input: ProviderSignInReferenceInput) => Promise<void>
  // 114.a.4
  /** The worktree every session sees: file text by relative posix path. The workspace defaults read from it. */
  workspaceFiles: Record<string, string>
  readWorkspaceFile: (input: WorkspacePathInput) => Promise<WorkspaceFile>
  listWorkspaceDirectory: (input: WorkspaceDirectoryInput) => Promise<WorkspaceDirectoryListing>
  listWorkspaceFiles: (input: SessionReferenceInput) => Promise<WorkspaceFileIndex>
  statWorkspacePaths: (input: StatWorkspacePathsInput) => Promise<WorkspaceStatItem[]>
  /** 114.a.5: honours the precondition like the helper, then stores the text in `workspaceFiles`. */
  writeWorkspaceFile: (input: WriteWorkspaceFileInput) => Promise<FileVersion>
  /** 114.a.6: the committed text by relative posix path. A path without an entry is not in HEAD. */
  headFiles: Record<string, string>
  readWorkspaceHeadText: (input: WorkspacePathInput) => Promise<WorkspaceHeadText>
  /**
   * 114.b.E: the checked-out branch. Null (the default) is a worktree without git. A string makes the worktree a
   * repository whose changes the default `readWorkspaceGitStatus` derives from `workspaceFiles` against `headFiles`.
   */
  gitBranch: string | null
  readWorkspaceGitStatus: (input: SessionReferenceInput) => Promise<WorkspaceGitStatus>
  // 114.a.3
  /** Runs before a follow is accepted. Reject to refuse it (for example `too_many_subscriptions`); delay to hold the answer. */
  followSessionHistory: (input: FollowSessionHistoryInput) => Promise<void>
  /** Events `readSessionHistory` returns per session id. A session without an entry reads as empty. */
  historyEvents: Record<string, HistoryEventView[]>
  // 114.b.P
  /** What `listSlashCommands` does. Defaults to {@link SCRIPTED_SLASH_COMMANDS}, the same list for every node. */
  listSlashCommands: (input: { readonly nodeId: NodeId }) => Promise<SlashCommand[]>
  // 114.b.S
  /** The node's settings as the helper shows them. A secret row never holds its value; `secretValues` does. */
  sloSettings: SloSettingsView
  /** Saved secret values by name: what a reveal returns. */
  secretValues: Record<string, string>
  readSloSettings: (input: SettingsNodeInput) => Promise<SloSettingsView>
  /** Honours the revision like the helper (`file_changed`), then applies the changes to `sloSettings`. */
  saveSloSettings: (input: SaveSloSettingsInput) => Promise<SloSettingsView>
  revealSloSetting: (input: RevealSloSettingInput) => Promise<string | null>
  /** The user skills folder: file text by relative posix path (`<slug>/SKILL.md`). */
  userSkillFiles: Record<string, string>
  listUserSkills: (input: SettingsNodeInput) => Promise<UserSkillList>
  createUserSkill: (input: CreateUserSkillInput) => Promise<UserSkillCreated>
  statUserSkillPaths: (input: StatUserSkillPathsInput) => Promise<WorkspaceStatItem[]>
  listUserSkillDirectory: (input: UserSkillDirectoryInput) => Promise<WorkspaceDirectoryListing>
  listUserSkillFiles: (input: SettingsNodeInput) => Promise<WorkspaceFileIndex>
  readUserSkillFile: (input: UserSkillPathInput) => Promise<WorkspaceFile>
  writeUserSkillFile: (input: WriteUserSkillFileInput) => Promise<FileVersion>
  // 114.b.S2
  /** The node's `~/.slo` instruction files: text by name (`SLO.md`, `ALWAYS_FOLLOW.md`); absent means no file. */
  sloInstructionFiles: Record<string, string>
  listSloInstructions: (input: SettingsNodeInput) => Promise<SloInstructionList>
  statSloInstructionPaths: (input: StatSloInstructionPathsInput) => Promise<WorkspaceStatItem[]>
  readSloInstructionFile: (input: SloInstructionPathInput) => Promise<WorkspaceFile>
  writeSloInstructionFile: (input: WriteSloInstructionFileInput) => Promise<FileVersion>
}

export interface ScriptedDesktopBridge {
  readonly bridge: SloDesktopBridge
  readonly script: BridgeScript
  /** Every call, in the order the renderer made it. */
  readonly calls: readonly BridgeCall[]
  callsTo(method: keyof SloDesktopBridge): BridgeCall[]
  /** Delivers a `hostStopped` notice to every listener, as `main` does when a host exits. */
  emitHostStopped(notice: HostStoppedNotice): void
  /** Delivers a helper status to every listener, as `main` does when the helper stops or returns. */
  emitHelperStatus(status: HelperStatus): void
  /** Delivers a node status to every listener, as `main` does when a node connects, fails or drops. */
  emitNodeStatus(node: NodeView): void
  /** Delivers a sign-in update to every listener, as `main` does for the running attempt. */
  emitProviderSignInUpdate(update: ProviderSignInUpdate): void
  /** Delivers a follow update to every subscription that is still open. */
  emitFollowUpdate(update: HistoryFollowUpdate): void
  /** Number of follow subscriptions that were opened and not yet released. */
  openFollowCount(): number
  // 114.a.3
  /** Delivers a follow update to the open subscriptions of one session only. */
  emitFollowUpdateTo(input: { readonly sessionId: string; readonly update: HistoryFollowUpdate }): void
  /** Session ids of the open subscriptions, in the order they opened. */
  openFollowSessionIds(): string[]
  /** `start:<id>` when a follow is asked for and `stop:<id>` when one is released, in order. */
  readonly followLog: readonly string[]
}

/** One registry command as the helper lists it (114.b.P). Tests override only the fields they read. */
export function buildSlashCommand(input: Partial<SlashCommand> & { readonly name: string }): SlashCommand {
  return { description: `${input.name} command`, aliases: [], argumentMode: 'none', usage: null, argumentHint: null, argumentChoices: [], ...input }
}

/** A cut of the real registry: one command per menu action (114.b.P §5.3), in display order. */
export const SCRIPTED_SLASH_COMMANDS: readonly SlashCommand[] = [
  buildSlashCommand({ name: 'help', description: 'this message', aliases: ['h', '?'] }),
  buildSlashCommand({ name: 'clear', description: 'clear the transcript' }),
  buildSlashCommand({ name: 'exit', description: 'quit the TUI', aliases: ['quit', 'q'] }),
  buildSlashCommand({ name: 'code', description: 'open a file', argumentMode: 'free_text', usage: '/code <path>', argumentHint: 'path' }),
  buildSlashCommand({ name: 'model', description: 'list, refresh, or switch supported models', argumentMode: 'enumerated', argumentChoices: ['refresh'] }),
  buildSlashCommand({ name: 'reasoning', description: 'list or switch reasoning level', argumentMode: 'enumerated' }),
  buildSlashCommand({ name: 'tree', description: 'show session history as a tree', argumentMode: 'enumerated', argumentChoices: ['textual', 'markdown', 'html'] }),
  buildSlashCommand({ name: 'compact', description: 'compact session history now' }),
  buildSlashCommand({ name: 'rename', description: 'rename the current session', argumentMode: 'free_text', argumentHint: 'session name' })
]

export interface CreateScriptedBridgeOptions {
  readonly sessions: readonly SidebarSession[]
  readonly preferences?: DesktopPreferences
}

const DEFAULT_PREFERENCES: DesktopPreferences = { selectedSessionId: null, sidebarWidthPx: 300 }

// 114.b.S
/** One settings row as the helper would send it; tests override what they need. */
export function buildSloSetting(input: Partial<SloSetting> & { readonly name: string }): SloSetting {
  return {
    label: input.name,
    group: 'Folders',
    description: `What ${input.name} does.`,
    kind: 'text',
    choices: [],
    defaultHint: '',
    isSecret: false,
    savedValue: null,
    hasSavedValue: false,
    environmentValue: null,
    isSetByEnvironment: false,
    ...input
  }
}

/** A small catalog: a folder, a choice and a secret, in two groups. */
const DEFAULT_SLO_SETTINGS: readonly SloSetting[] = [
  buildSloSetting({ name: 'SLO_KB_DIR', label: 'Knowledge base folder', kind: 'path', defaultHint: '$SLO_HOME/KnowledgeBase/KB' }),
  buildSloSetting({ name: 'SLO_LOG_LEVEL', label: 'Log level', group: 'Diagnostics', kind: 'choice', choices: ['DEBUG', 'INFO'], defaultHint: 'INFO' }),
  buildSloSetting({ name: 'SLO_OPENROUTER_API_KEY', label: 'OpenRouter API key', group: 'Models and providers', kind: 'secret', isSecret: true })
]

/** Scripted skill and instruction writes reuse the workspace write; the session id is a placeholder the helper never sees. */
const SCRIPTED_FOLDER_SESSION_ID: string = '00000000-0000-4000-8000-000000000000'

const SCRIPTED_REMOTE_NODE_ID: string = '0b7e6c52-9f1a-4d4e-8c2b-3a5f6e7d8c90'

const PROVIDER_DISPLAY_NAMES: Readonly<Record<ProviderId, string>> = {
  anthropic: 'Anthropic (Claude / Claude Code)',
  openai: 'OpenAI (ChatGPT)',
  kimi_for_coding: 'Kimi For Coding',
  openrouter: 'OpenRouter'
}

/** The methods each provider offers in the real helper (113.a.2.8 §4.1, A3). */
const PROVIDER_METHODS: Readonly<Record<ProviderId, ProviderAuthentication['methods']>> = {
  anthropic: ['browser_authorization', 'api_key'],
  openai: ['browser_authorization', 'device_authorization', 'api_key'],
  kimi_for_coding: ['api_key'],
  openrouter: ['api_key']
}

/** One provider row as `listProviderAuthentications` returns it. Tests override only the fields they read. */
export function buildProviderAuthentication(input: {
  readonly provider: ProviderId
  readonly state?: ProviderAuthentication['state']
  readonly source?: ProviderAuthentication['source']
  readonly authType?: ProviderAuthentication['authType']
  readonly subject?: string | null
  readonly expiresAt?: string | null
  readonly notice?: string | null
}): ProviderAuthentication {
  return {
    provider: input.provider,
    displayName: PROVIDER_DISPLAY_NAMES[input.provider],
    methods: [...PROVIDER_METHODS[input.provider]],
    state: input.state ?? 'signed_out',
    source: input.source ?? null,
    authType: input.authType ?? null,
    subject: input.subject ?? null,
    expiresAt: input.expiresAt ?? null,
    notice: input.notice ?? null
  }
}

/** The local node as `listNodes` shows it: always first, connected unless a test scripts otherwise. */
export function buildLocalNodeView(): NodeView {
  return {
    nodeId: LOCAL_NODE_ID,
    kind: 'local',
    label: 'Local',
    target: null,
    state: 'connected',
    failure: null,
    nextAttemptAt: null,
    sessionsReadAt: null
  }
}

export function buildSidebarSession(input: {
  readonly sessionId: string
  readonly label: string
  readonly availability: SessionAvailability
  /** Defaults to `idle`. A live idle sub-agent is finished, so the sidebar hides it by default (113.a.2.12 §4). */
  readonly activity?: SessionActivity
  readonly hostedByThisDesktop?: boolean
  /** Defaults to the local node. */
  readonly nodeId?: NodeId
  /** Defaults to `null`: a primary session with no parent (113.a.2.12). */
  readonly parentSessionId?: string | null
  /** Defaults to `primary`. */
  readonly sessionRole?: SessionRole
  /** Defaults to 2026-11-28T10:00:00Z. Sibling order follows it (113.a.2.12 §4). */
  readonly updatedAt?: string
}): SidebarSession {
  return {
    sessionId: input.sessionId,
    nodeId: input.nodeId ?? LOCAL_NODE_ID,
    label: input.label,
    topicName: null,
    shortId: input.sessionId.slice(0, 8),
    projectPath: '/work/slo',
    projectName: 'slo',
    updatedAt: input.updatedAt ?? '2026-11-28T10:00:00Z',
    availability: input.availability,
    activity: input.activity ?? 'idle',
    ownerKind: input.availability === 'live' ? 'tui' : null,
    parentSessionId: input.parentSessionId ?? null,
    sessionRole: input.sessionRole ?? 'primary',
    hidden: false,
    hostedByThisDesktop: input.hostedByThisDesktop ?? false
  }
}

/** A receipt the helper returns for a prompt it queued. Tests script other states when needed. */
export function queuedReceipt({ sessionId, clientMessageId }: SendPromptInput): PromptReceipt {
  return { clientMessageId, sessionId, state: 'queued', messageIndex: 1, cancelReason: null }
}

export function createScriptedBridge({ sessions, preferences = DEFAULT_PREFERENCES }: CreateScriptedBridgeOptions): ScriptedDesktopBridge {
  const calls: BridgeCall[] = []
  const acceptedSettingsRequests: Map<string, string> = new Map()
  const hostStoppedListeners: ((notice: HostStoppedNotice) => void)[] = []
  const nodeStatusListeners: ((node: NodeView) => void)[] = []
  const providerSignInListeners: ((update: ProviderSignInUpdate) => void)[] = []
  const script: BridgeScript = {
    sessions: [...sessions],
    hiddenSessions: [],
    preferences: { ...preferences },
    hideSession: async (): Promise<void> => undefined,
    unhideSession: async ({ sessionId }: SessionReferenceInput): Promise<void> => {
      script.hiddenSessions = script.hiddenSessions.filter((hidden: LocalSessionSummary): boolean => hidden.sessionId !== sessionId)
    },
    startSession: async (): Promise<HostStartResult> => ({ outcome: 'cancelled' }),
    resumeSession: async ({ sessionId }: SessionReferenceInput): Promise<HostStartResult> => ({ outcome: 'ready', sessionId }),
    sendPrompt: async (input: SendPromptInput): Promise<PromptReceipt> => queuedReceipt(input),
    getPromptReceipt: async (): Promise<PromptReceipt> => {
      throw new DesktopBridgeError({ code: 'prompt_not_found', message: 'Prompt not found.' })
    },
    stopSession: async (): Promise<void> => undefined,
    models: [],
    getSessionSettings: async ({ sessionId }: SessionReferenceInput): Promise<SessionSettings> => {
      const isLive: boolean = script.sessions.find((session) => session.sessionId === sessionId)?.availability === 'live'
      return isLive
        ? { modelName: 'claude-opus-5-5', reasoningLevel: 'high', source: 'live', canChange: true }
        : { modelName: 'claude-opus-5-5', reasoningLevel: null, source: 'saved', canChange: false }
    },
    requestSessionSettings: async ({ sessionId, clientRequestId }: RequestSessionSettingsInput): Promise<SettingsReceipt> => {
      acceptedSettingsRequests.set(clientRequestId, sessionId)
      return { clientRequestId, sessionId, state: 'pending', outcomeMessage: null }
    },
    getSettingsReceipt: async ({ clientRequestId }: GetSettingsReceiptInput): Promise<SettingsReceipt> => ({
      clientRequestId,
      sessionId: acceptedSettingsRequests.get(clientRequestId) ?? '',
      state: 'applied',
      outcomeMessage: null
    }),
    copyText: async (): Promise<void> => undefined,
    reconnect: async (): Promise<void> => undefined,
    nodes: [buildLocalNodeView()],
    addRemoteNode: async ({ label, sshHost }: AddRemoteNodeInput): Promise<NodeView> => ({
      nodeId: SCRIPTED_REMOTE_NODE_ID,
      kind: 'ssh',
      label,
      target: sshHost,
      state: 'connecting',
      failure: null,
      nextAttemptAt: null,
      sessionsReadAt: null
    }),
    removeRemoteNode: async (): Promise<void> => undefined,
    connectRemoteNode: async (): Promise<void> => undefined,
    disconnectRemoteNode: async (): Promise<void> => undefined,
    providerAuthentications: [
      buildProviderAuthentication({ provider: 'anthropic' }),
      buildProviderAuthentication({ provider: 'openai' }),
      buildProviderAuthentication({ provider: 'kimi_for_coding' }),
      buildProviderAuthentication({ provider: 'openrouter' })
    ],
    listProviderAuthentications: async (): Promise<ProviderAuthentication[]> => [...script.providerAuthentications],
    startProviderSignIn: async (): Promise<void> => undefined,
    submitAuthorizationResponse: async (): Promise<void> => undefined,
    cancelProviderSignIn: async (): Promise<void> => undefined,
    openAuthorizationPage: async (): Promise<void> => undefined,
    copyAuthorizationLink: async (): Promise<void> => undefined,
    workspaceFiles: {},
    readWorkspaceFile: async ({ path }: WorkspacePathInput): Promise<WorkspaceFile> => readScriptedFile({ files: script.workspaceFiles, path }),
    listWorkspaceDirectory: async ({ directory }: WorkspaceDirectoryInput): Promise<WorkspaceDirectoryListing> => ({
      directory,
      entries: listScriptedDirectory({ files: script.workspaceFiles, directory }),
      truncated: false
    }),
    listWorkspaceFiles: async (): Promise<WorkspaceFileIndex> => ({ paths: Object.keys(script.workspaceFiles).sort(), truncated: false }),
    statWorkspacePaths: async ({ paths }: StatWorkspacePathsInput): Promise<WorkspaceStatItem[]> =>
      paths.map((path: string): WorkspaceStatItem => statScriptedFile({ files: script.workspaceFiles, path })),
    writeWorkspaceFile: async (input: WriteWorkspaceFileInput): Promise<FileVersion> => writeScriptedFile({ files: script.workspaceFiles, input }),
    headFiles: {},
    readWorkspaceHeadText: async ({ path }: WorkspacePathInput): Promise<WorkspaceHeadText> => {
      const relative: string = normaliseScriptedPath({ path })
      const text: string | undefined = script.headFiles[relative]
      return { path: relative, existsInHead: text !== undefined, text: text ?? null, isBinary: false, reason: null }
    },
    gitBranch: null,
    readWorkspaceGitStatus: async (): Promise<WorkspaceGitStatus> =>
      script.gitBranch === null
        ? { isRepository: false, branch: null, changes: [], truncated: false }
        : { isRepository: true, branch: script.gitBranch, changes: scriptedChanges({ files: script.workspaceFiles, headFiles: script.headFiles }), truncated: false },
    followSessionHistory: async (): Promise<void> => undefined,
    historyEvents: {},
    listSlashCommands: async (): Promise<SlashCommand[]> => SCRIPTED_SLASH_COMMANDS.map((command) => ({ ...command })),
    sloSettings: { settingsFile: '/home/me/.slo/settings.json', revision: null, settings: [...DEFAULT_SLO_SETTINGS] },
    secretValues: {},
    readSloSettings: async (): Promise<SloSettingsView> => script.sloSettings,
    saveSloSettings: async (input: SaveSloSettingsInput): Promise<SloSettingsView> => saveScriptedSettings({ script, input }),
    revealSloSetting: async ({ name }: RevealSloSettingInput): Promise<string | null> => script.secretValues[name] ?? null,
    userSkillFiles: {},
    listUserSkills: async (): Promise<UserSkillList> => ({ folder: '/home/me/.slo/user_skills', skills: listScriptedSkills({ files: script.userSkillFiles }), truncated: false }),
    createUserSkill: async (input: CreateUserSkillInput): Promise<UserSkillCreated> => createScriptedSkill({ files: script.userSkillFiles, input }),
    statUserSkillPaths: async ({ paths }: StatUserSkillPathsInput): Promise<WorkspaceStatItem[]> =>
      paths.map((path: string): WorkspaceStatItem => statScriptedFile({ files: script.userSkillFiles, path })),
    listUserSkillDirectory: async ({ directory }: UserSkillDirectoryInput): Promise<WorkspaceDirectoryListing> => ({
      directory,
      entries: listScriptedDirectory({ files: script.userSkillFiles, directory }),
      truncated: false
    }),
    listUserSkillFiles: async (): Promise<WorkspaceFileIndex> => ({ paths: Object.keys(script.userSkillFiles).sort(), truncated: false }),
    readUserSkillFile: async ({ path }: UserSkillPathInput): Promise<WorkspaceFile> => readScriptedFile({ files: script.userSkillFiles, path }),
    writeUserSkillFile: async (input: WriteUserSkillFileInput): Promise<FileVersion> =>
      writeScriptedFile({ files: script.userSkillFiles, input: { ...input, sessionId: SCRIPTED_FOLDER_SESSION_ID } }),
    // 114.b.S2
    sloInstructionFiles: {},
    listSloInstructions: async (): Promise<SloInstructionList> => ({
      folder: '/home/me/.slo',
      documents: SloInstructionPathSchema.options.map((path) => ({
        path,
        role: path === 'SLO.md' ? ('global' as const) : ('always_follow' as const),
        exists: script.sloInstructionFiles[path] !== undefined
      }))
    }),
    statSloInstructionPaths: async ({ paths }: StatSloInstructionPathsInput): Promise<WorkspaceStatItem[]> =>
      paths.map((path: string): WorkspaceStatItem => statScriptedFile({ files: script.sloInstructionFiles, path })),
    readSloInstructionFile: async ({ path }: SloInstructionPathInput): Promise<WorkspaceFile> => readScriptedFile({ files: script.sloInstructionFiles, path }),
    writeSloInstructionFile: async (input: WriteSloInstructionFileInput): Promise<FileVersion> =>
      writeScriptedFile({ files: script.sloInstructionFiles, input: { ...input, sessionId: SCRIPTED_FOLDER_SESSION_ID } })
  }
  const followLog: string[] = []
  const openFollows: { readonly sessionId: string; readonly onUpdate: (update: HistoryFollowUpdate) => void }[] = []
  const helperStatusListeners: ((status: HelperStatus) => void)[] = []

  function record<TResult>(method: keyof SloDesktopBridge, input: unknown, run: () => Promise<TResult>): Promise<TResult> {
    calls.push({ method, input })
    return run()
  }

  const bridge: SloDesktopBridge = {
    listSessions: () => record('listSessions', undefined, async () => [...script.sessions]),
    readSessionHistory: (input) =>
      record('readSessionHistory', input, async (): Promise<HistoryPage> => {
        const events: HistoryEventView[] = script.historyEvents[input.sessionId] ?? []
        return {
          sessionId: input.sessionId,
          events: [...events],
          lastSequence: events.reduce((highest: number, event: HistoryEventView): number => Math.max(highest, event.sequence), 0),
          revision: 'rev-1',
          earlierOmitted: false
        }
      }),
    followSessionHistory: (input: FollowSessionHistoryInput & { onUpdate: (update: HistoryFollowUpdate) => void }) =>
      record('followSessionHistory', { sessionId: input.sessionId, nodeId: input.nodeId, afterSequence: input.afterSequence, revision: input.revision }, async () => {
        followLog.push(`start:${input.sessionId}`)
        await script.followSessionHistory(input)
        const follow = { sessionId: input.sessionId, onUpdate: input.onUpdate }
        openFollows.push(follow)
        return (): void => {
          const index: number = openFollows.indexOf(follow)
          if (index < 0) return
          followLog.push(`stop:${input.sessionId}`)
          openFollows.splice(index, 1)
        }
      }),
    reconnect: () => record('reconnect', undefined, () => script.reconnect()),
    onHelperStatus: (listener: (status: HelperStatus) => void) => {
      helperStatusListeners.push(listener)
      return (): void => {
        helperStatusListeners.splice(helperStatusListeners.indexOf(listener), 1)
      }
    },
    sendPrompt: (input) => record('sendPrompt', input, () => script.sendPrompt(input)),
    getPromptReceipt: (input) => record('getPromptReceipt', input, () => script.getPromptReceipt(input)),
    listModels: (input) => record('listModels', input, async () => [...script.models]),
    getSessionSettings: (input) => record('getSessionSettings', input, () => script.getSessionSettings(input)),
    requestSessionSettings: (input) => record('requestSessionSettings', input, () => script.requestSessionSettings(input)),
    getSettingsReceipt: (input) => record('getSettingsReceipt', input, () => script.getSettingsReceipt(input)),
    hideSession: (input) => record('hideSession', input, () => script.hideSession(input)),
    getPreferences: () => record('getPreferences', undefined, async () => ({ ...script.preferences })),
    savePreferences: (input: PreferencesUpdate) =>
      record('savePreferences', input, async (): Promise<DesktopPreferences> => {
        script.preferences = {
          selectedSessionId:
            input.selectedSessionId !== undefined ? input.selectedSessionId : script.preferences.selectedSessionId,
          sidebarWidthPx: input.sidebarWidthPx ?? script.preferences.sidebarWidthPx
        }
        return { ...script.preferences }
      }),
    listHiddenSessions: () => record('listHiddenSessions', undefined, async () => [...script.hiddenSessions]),
    unhideSession: (input) => record('unhideSession', input, () => script.unhideSession(input)),
    startSession: () => record('startSession', undefined, () => script.startSession()),
    resumeSession: (input) => record('resumeSession', input, () => script.resumeSession(input)),
    stopSession: (input) => record('stopSession', input, () => script.stopSession(input)),
    copyText: (input: CopyTextInput) => record('copyText', input, () => script.copyText(input)),
    listNodes: () => record('listNodes', undefined, async () => [...script.nodes]),
    addRemoteNode: (input) => record('addRemoteNode', input, () => script.addRemoteNode(input)),
    removeRemoteNode: (input) => record('removeRemoteNode', input, () => script.removeRemoteNode(input)),
    connectRemoteNode: (input) => record('connectRemoteNode', input, () => script.connectRemoteNode(input)),
    disconnectRemoteNode: (input) => record('disconnectRemoteNode', input, () => script.disconnectRemoteNode(input)),
    listProviderAuthentications: () => record('listProviderAuthentications', undefined, () => script.listProviderAuthentications()),
    startProviderSignIn: (input) => record('startProviderSignIn', input, () => script.startProviderSignIn(input)),
    submitAuthorizationResponse: (input) => record('submitAuthorizationResponse', input, () => script.submitAuthorizationResponse(input)),
    cancelProviderSignIn: (input) => record('cancelProviderSignIn', input, () => script.cancelProviderSignIn(input)),
    openAuthorizationPage: (input) => record('openAuthorizationPage', input, () => script.openAuthorizationPage(input)),
    copyAuthorizationLink: (input) => record('copyAuthorizationLink', input, () => script.copyAuthorizationLink(input)),
    statWorkspacePaths: (input) => record('statWorkspacePaths', input, () => script.statWorkspacePaths(input)),
    listWorkspaceDirectory: (input) => record('listWorkspaceDirectory', input, () => script.listWorkspaceDirectory(input)),
    listWorkspaceFiles: (input) => record('listWorkspaceFiles', input, () => script.listWorkspaceFiles(input)),
    readWorkspaceFile: (input) => record('readWorkspaceFile', input, () => script.readWorkspaceFile(input)),
    writeWorkspaceFile: (input) => record('writeWorkspaceFile', input, () => script.writeWorkspaceFile(input)),
    readWorkspaceHeadText: (input) => record('readWorkspaceHeadText', input, () => script.readWorkspaceHeadText(input)),
    listSlashCommands: (input) => record('listSlashCommands', input, () => script.listSlashCommands({ nodeId: input?.nodeId ?? LOCAL_NODE_ID })),
    readWorkspaceGitStatus: (input) => record('readWorkspaceGitStatus', input, () => script.readWorkspaceGitStatus(input)),
    // 114.b.S
    readSloSettings: (input) => record('readSloSettings', input, () => script.readSloSettings(input)),
    saveSloSettings: (input) => record('saveSloSettings', input, () => script.saveSloSettings(input)),
    revealSloSetting: (input) => record('revealSloSetting', input, () => script.revealSloSetting(input)),
    listUserSkills: (input) => record('listUserSkills', input, () => script.listUserSkills(input)),
    createUserSkill: (input) => record('createUserSkill', input, () => script.createUserSkill(input)),
    statUserSkillPaths: (input) => record('statUserSkillPaths', input, () => script.statUserSkillPaths(input)),
    listUserSkillDirectory: (input) => record('listUserSkillDirectory', input, () => script.listUserSkillDirectory(input)),
    listUserSkillFiles: (input) => record('listUserSkillFiles', input, () => script.listUserSkillFiles(input)),
    readUserSkillFile: (input) => record('readUserSkillFile', input, () => script.readUserSkillFile(input)),
    writeUserSkillFile: (input) => record('writeUserSkillFile', input, () => script.writeUserSkillFile(input)),
    // 114.b.S2
    listSloInstructions: (input) => record('listSloInstructions', input, () => script.listSloInstructions(input)),
    statSloInstructionPaths: (input) => record('statSloInstructionPaths', input, () => script.statSloInstructionPaths(input)),
    readSloInstructionFile: (input) => record('readSloInstructionFile', input, () => script.readSloInstructionFile(input)),
    writeSloInstructionFile: (input) => record('writeSloInstructionFile', input, () => script.writeSloInstructionFile(input)),
    onProviderSignInUpdate: (listener: (update: ProviderSignInUpdate) => void) => {
      providerSignInListeners.push(listener)
      return (): void => {
        const index: number = providerSignInListeners.indexOf(listener)
        if (index >= 0) providerSignInListeners.splice(index, 1)
      }
    },
    onHostStopped: (listener: (notice: HostStoppedNotice) => void) => {
      hostStoppedListeners.push(listener)
      return (): void => {
        hostStoppedListeners.splice(hostStoppedListeners.indexOf(listener), 1)
      }
    },
    onNodeStatus: (listener: (node: NodeView) => void) => {
      nodeStatusListeners.push(listener)
      return (): void => {
        const index: number = nodeStatusListeners.indexOf(listener)
        if (index >= 0) nodeStatusListeners.splice(index, 1)
      }
    }
  }

  return {
    bridge,
    script,
    calls,
    callsTo: (method: keyof SloDesktopBridge): BridgeCall[] => calls.filter((call: BridgeCall): boolean => call.method === method),
    emitHostStopped: (notice: HostStoppedNotice): void => {
      for (const listener of [...hostStoppedListeners]) listener(notice)
    },
    emitHelperStatus: (status: HelperStatus): void => {
      for (const listener of [...helperStatusListeners]) listener(status)
    },
    emitNodeStatus: (node: NodeView): void => {
      for (const listener of [...nodeStatusListeners]) listener(node)
    },
    emitProviderSignInUpdate: (update: ProviderSignInUpdate): void => {
      for (const listener of [...providerSignInListeners]) listener(update)
    },
    emitFollowUpdate: (update: HistoryFollowUpdate): void => {
      for (const follow of [...openFollows]) follow.onUpdate(update)
    },
    openFollowCount: (): number => openFollows.length,
    emitFollowUpdateTo: ({ sessionId, update }: { readonly sessionId: string; readonly update: HistoryFollowUpdate }): void => {
      for (const follow of openFollows.filter((candidate) => candidate.sessionId === sessionId)) follow.onUpdate(update)
    },
    openFollowSessionIds: (): string[] => openFollows.map((follow) => follow.sessionId),
    followLog
  }
}

export interface MountedDesktopApp {
  readonly root: HTMLElement
  readonly app: DesktopApp
  dispose(): void
}

/** Starts a real `DesktopApp` in a detached-from-test root, and returns a disposer that removes it. */
/** The worktree root of every scripted session (`buildSidebarSession` sets it as `projectPath`). */
const SCRIPTED_PROJECT_PATH: string = '/work/slo'

/** The helper's path normalisation, enough for renderer tests: `./x`, `x` and the absolute spelling are one file. */
function normaliseScriptedPath({ path }: { readonly path: string }): string {
  const withoutRoot: string = path.startsWith(`${SCRIPTED_PROJECT_PATH}/`) ? path.slice(SCRIPTED_PROJECT_PATH.length + 1) : path
  return withoutRoot.replace(/^(\.\/)+/, '')
}

/** Reads a scripted file as the helper and main would: not found, a folder, or the whole text. */
function readScriptedFile({ files, path }: { readonly files: Record<string, string>; readonly path: string }): WorkspaceFile {
  const relative: string = normaliseScriptedPath({ path })
  if (path.split('/').includes('..')) {
    throw new DesktopBridgeError({ code: 'path_outside_worktree', message: "This path is outside the session's worktree." })
  }
  const text: string | undefined = files[relative]
  if (text === undefined) {
    const isFolder: boolean = Object.keys(files).some((filePath: string) => filePath.startsWith(`${relative}/`))
    throw isFolder
      ? new DesktopBridgeError({ code: 'not_a_file', message: 'That path is a folder, not a file.' })
      : new DesktopBridgeError({ code: 'file_not_found', message: 'File not found.' })
  }
  const version: FileVersion = scriptedVersionOf({ text })
  return {
    path: relative,
    text,
    version,
    totalBytes: version.sizeBytes,
    isEditable: true,
    readOnlyReason: null,
    lineEnding: text.includes('\n') ? 'lf' : 'none'
  }
}

/**
 * A scripted file's version, derived from its text alone: any change of the text changes the stamp and the hash, so
 * a stat sees an "agent edit" made by assigning `script.workspaceFiles[path]`.
 */
export function scriptedVersionOf({ text }: { readonly text: string }): FileVersion {
  const sha256: string = createHash('sha256').update(text, 'utf8').digest('hex')
  return { mtimeNs: `17648400${BigInt(`0x${sha256.slice(0, 12)}`)}`, sizeBytes: new TextEncoder().encode(text).length, sha256 }
}

/** Stats a scripted file as the helper would: its stamp, or `file_not_found` in place. */
function statScriptedFile({ files, path }: { readonly files: Record<string, string>; readonly path: string }): WorkspaceStatItem {
  const text: string | undefined = files[normaliseScriptedPath({ path })]
  if (text === undefined) {
    return { path, outcome: 'error', entry: null, stamp: null, error: { code: 'file_not_found', message: 'File not found.' } }
  }
  const { mtimeNs, sizeBytes } = scriptedVersionOf({ text })
  return { path, outcome: 'ok', entry: null, stamp: { mtimeNs, sizeBytes }, error: null }
}

/** Writes a scripted file only when its precondition holds, like `workspace_write` (D13). */
function writeScriptedFile({ files, input }: { readonly files: Record<string, string>; readonly input: WriteWorkspaceFileInput }): FileVersion {
  const relative: string = normaliseScriptedPath({ path: input.path })
  const current: string | undefined = files[relative]
  const holds: boolean =
    input.precondition === 'must_not_exist'
      ? current === undefined
      : current !== undefined && scriptedVersionOf({ text: current }).sha256 === input.expectedVersion?.sha256
  if (!holds) throw new DesktopBridgeError({ code: 'file_changed', message: 'The file changed on disk after it was opened.' })
  files[relative] = input.text
  return scriptedVersionOf({ text: input.text })
}

/** The direct children of one scripted folder: folders first, then files, by name. */
function listScriptedDirectory({ files, directory }: { readonly files: Record<string, string>; readonly directory: string }): WorkspaceEntry[] {
  const prefix: string = directory === '' ? '' : `${directory}/`
  const children: Map<string, WorkspaceEntry> = new Map()
  for (const filePath of Object.keys(files)) {
    if (!filePath.startsWith(prefix)) continue
    const [name, ...rest] = filePath.slice(prefix.length).split('/')
    const kind: WorkspaceEntry['kind'] = rest.length > 0 ? 'directory' : 'file'
    children.set(name, { name, path: `${prefix}${name}`, kind, sizeBytes: kind === 'file' ? files[filePath].length : null, isSymlink: false })
  }
  return [...children.values()].sort(
    (left: WorkspaceEntry, right: WorkspaceEntry) => Number(left.kind === 'file') - Number(right.kind === 'file') || left.name.localeCompare(right.name)
  )
}

/**
 * 114.b.S2: the instant the mounted app renders its sidebar at. Fixed, so the fixture sessions (late November 2026)
 * stay inside the 40-day window whatever day the tests run.
 */
export const SCRIPTED_NOW_MS: number = Date.parse('2026-12-04T12:00:00Z')

export function mountDesktopApp({ bridge }: { readonly bridge: SloDesktopBridge }): MountedDesktopApp {
  const root: HTMLElement = document.createElement('div')
  document.body.append(root)
  const app: DesktopApp = new DesktopApp({
    bridge,
    root,
    settingsTimings: { pollIntervalMs: 5, giveUpAfterMs: 5_000 },
    clock: (): number => SCRIPTED_NOW_MS
  })
  app.start()
  return {
    root,
    app,
    dispose: (): void => {
      app.dispose()
      root.remove()
    }
  }
}

/** The composer's textarea inside a mounted app. */
export function composerTextarea(root: HTMLElement): HTMLTextAreaElement {
  const textarea: HTMLTextAreaElement | null = root.querySelector<HTMLTextAreaElement>('textarea')
  if (textarea === null) throw new Error('The composer textarea is not mounted')
  return textarea
}

/** Submits a draft the way a user does: types it, then presses Enter. */
export function pressEnterWithDraft({ root, text }: { readonly root: HTMLElement; readonly text: string }): void {
  const textarea: HTMLTextAreaElement = composerTextarea(root)
  textarea.value = text
  textarea.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))
}

/** The chat header's session title, or `null` when no session is open. */
export function chatHeadingText(root: HTMLElement): string | null {
  return root.querySelector('.chat-head h1')?.textContent ?? null
}

/** The reason line under a disabled composer, or an empty string. */
export function composerReasonText(root: HTMLElement): string {
  return root.querySelector('.composer-foot__reason')?.textContent ?? ''
}

/** 114.b.E: how the scripted worktree differs from HEAD, as `git status` would say it (sorted by path). */
function scriptedChanges({ files, headFiles }: { readonly files: Record<string, string>; readonly headFiles: Record<string, string> }): WorkspaceChangedFile[] {
  const paths: string[] = [...new Set([...Object.keys(files), ...Object.keys(headFiles)])].sort()
  return paths.flatMap((path: string): WorkspaceChangedFile[] => {
    if (!(path in headFiles)) return [{ path, change: 'untracked' }]
    if (!(path in files)) return [{ path, change: 'deleted' }]
    return files[path] === headFiles[path] ? [] : [{ path, change: 'modified' }]
  })
}

// 114.b.S
/** Saves like `slo_settings_write`: the revision must match, a secret's value goes to `secretValues` only. */
function saveScriptedSettings({ script, input }: { readonly script: BridgeScript; readonly input: SaveSloSettingsInput }): SloSettingsView {
  if (input.revision !== script.sloSettings.revision) {
    throw new DesktopBridgeError({ code: 'file_changed', message: 'Settings changed on this node since they were read. They were reloaded.' })
  }
  const settings: SloSetting[] = script.sloSettings.settings.map((setting: SloSetting): SloSetting => {
    const change = input.changes.find((candidate) => candidate.name === setting.name)
    if (change === undefined) return setting
    if (!setting.isSecret) return { ...setting, savedValue: change.value, hasSavedValue: change.value !== null }
    if (change.value === null) delete script.secretValues[setting.name]
    else script.secretValues[setting.name] = change.value
    return { ...setting, hasSavedValue: change.value !== null }
  })
  const revision: string = createHash('sha256').update(JSON.stringify([settings, script.secretValues])).digest('hex')
  script.sloSettings = { ...script.sloSettings, revision, settings }
  return script.sloSettings
}

/** Lists `<slug>/SKILL.md` files, named by their `name:` and `description:` front matter lines. */
function listScriptedSkills({ files }: { readonly files: Record<string, string> }): UserSkillSummary[] {
  return Object.keys(files)
    .filter((path: string) => path.endsWith('/SKILL.md'))
    .sort()
    .map((path: string): UserSkillSummary => {
      const slug: string = path.slice(0, -'/SKILL.md'.length)
      const text: string = files[path]
      return { slug, path, name: /^name: (.+)$/m.exec(text)?.[1] ?? slug, description: /^description: (.+)$/m.exec(text)?.[1] ?? '' }
    })
}

/** Creates a skill like `user_skill_create`: refused when the slug has a SKILL.md. */
function createScriptedSkill({ files, input }: { readonly files: Record<string, string>; readonly input: CreateUserSkillInput }): UserSkillCreated {
  const path: string = `${input.slug}/SKILL.md`
  if (files[path] !== undefined) throw new DesktopBridgeError({ code: 'user_skill_exists', message: `A skill named ${input.slug} already exists.` })
  files[path] = `---\nname: ${input.slug}\ndescription: ${input.description}\n---\n\n# ${input.slug}\n\n## Guidance\n\nFollow the steps.\n`
  return { path, version: scriptedVersionOf({ text: files[path] }) }
}
