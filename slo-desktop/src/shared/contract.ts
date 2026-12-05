/**
 * The single owner of every type that crosses the Electron bridge
 * (renderer ⇄ preload ⇄ main). Fields are camelCase; the snake_case helper wire
 * shape is converted in exactly one place, `src/main/helper/helperContract.ts`.
 *
 * Specification family 113 (113.a.2.1 – 113.a.2.5, 113.a.2.8, 113.a.2.9). Later slices extend this file;
 * they never add parallel bridge types elsewhere.
 */
import { z } from 'zod'

// ── Sessions (113.a.2.1, 113.a.2.3, 113.a.2.4) ─────────────────────────────────

export const SessionAvailabilitySchema = z.enum(['live', 'headless', 'stopped'])
export type SessionAvailability = z.infer<typeof SessionAvailabilitySchema>

export const SessionActivitySchema = z.enum(['working', 'idle', 'unknown'])
export type SessionActivity = z.infer<typeof SessionActivitySchema>

export const OwnerKindSchema = z.enum(['tui', 'desktop'])
export type OwnerKind = z.infer<typeof OwnerKindSchema>

/** How a session was started (113.a.2.12 §3): a TUI or session-host primary, a headless `slo run`, or a pool sub-agent. */
export const SessionRoleSchema = z.enum(['primary', 'headless', 'sub_agent'])
export type SessionRole = z.infer<typeof SessionRoleSchema>

export const SessionIdSchema = z.string().uuid()

// ── Nodes (113.a.2.9) ──────────────────────────────────────────────────────────

/** The node id of this computer. Every other node is a remote node reached over SSH. */
export const LOCAL_NODE_ID = 'local' as const

export const RemoteNodeIdSchema = z.string().uuid()
export const NodeIdSchema = z.union([z.literal(LOCAL_NODE_ID), RemoteNodeIdSchema])
export type NodeId = z.infer<typeof NodeIdSchema>

export const MAX_REMOTE_NODES = 16
export const NODE_LABEL_MAX_CHARS = 64

/** Host name, address or `~/.ssh/config` alias. No user part, no spaces, never starts with `-`. */
export const SSH_HOST_PATTERN = /^[A-Za-z0-9_][A-Za-z0-9._:%-]{0,252}$/
/** Login name. Never starts with `-`. */
export const SSH_USER_PATTERN = /^[A-Za-z0-9_][A-Za-z0-9._-]{0,31}$/
/** A local key path: starts with `/` or `~/`, one line, no NUL. */
export const IDENTITY_FILE_PATTERN = /^(?:\/|~\/)[^\0\r\n]+$/
/**
 * The `slo` command on the remote node: a bare name, an absolute path, or a `~/` path.
 * ssh hands this text to the remote login shell, so only shell-inert characters are allowed.
 */
export const REMOTE_SLO_PATH_PATTERN = /^(?!-)(?:~\/|\/)?[A-Za-z0-9._+-]+(?:\/[A-Za-z0-9._+-]+)*$/

/** What the user types to add a remote node (113.a.2.9 §4.1). Null fields fall back to ssh's own config. */
export const AddRemoteNodeInputSchema = z.object({
  label: z.string().trim().min(1).max(NODE_LABEL_MAX_CHARS),
  sshHost: z.string().regex(SSH_HOST_PATTERN),
  /** Null uses the port from `~/.ssh/config`, or 22. */
  sshPort: z.number().int().min(1).max(65_535).nullable(),
  /** Null uses the user from `~/.ssh/config`, or the local login name. */
  sshUser: z.string().regex(SSH_USER_PATTERN).nullable(),
  /** Null uses the agent and `~/.ssh/config`. */
  identityFile: z.string().max(4096).regex(IDENTITY_FILE_PATTERN).nullable(),
  /** Null runs `slo`. */
  sloPath: z.string().max(255).regex(REMOTE_SLO_PATH_PATTERN).nullable()
})
export type AddRemoteNodeInput = z.infer<typeof AddRemoteNodeInputSchema>

export const NodeKindSchema = z.enum(['local', 'ssh'])
export type NodeKind = z.infer<typeof NodeKindSchema>

export const NodeConnectionStateSchema = z.enum(['disconnected', 'connecting', 'connected', 'failed'])
export type NodeConnectionState = z.infer<typeof NodeConnectionStateSchema>

export const NodeFailureKindSchema = z.enum([
  'auth_failed',
  'host_key_rejected',
  'unreachable',
  'slo_not_found',
  'helper_unsupported',
  'timeout',
  'connection_lost',
  /** The local `ssh` executable did not start, so no node can be reached until it is installed or configured. */
  'ssh_unavailable',
  /** Another desktop helper already runs for this OS user on the node, so this one must not start (113.a.2.11). */
  'helper_already_running',
  /** The desktop helper on the node could not create its instance lock, so it did not start (113.a.2.11). */
  'helper_lock_unavailable'
])
export type NodeFailureKind = z.infer<typeof NodeFailureKindSchema>

export const NodeFailureSchema = z.object({
  kind: NodeFailureKindSchema,
  /** Fixed wording per kind (113.a.2.9 §5.3), saying what the user can do. */
  message: z.string().min(1),
  /** Last stderr line, control characters removed, at most 200 characters. Plain text only. */
  detail: z.string().max(200).nullable(),
  /** True when the desktop will try again by itself. */
  willRetry: z.boolean()
})
export type NodeFailure = z.infer<typeof NodeFailureSchema>

export const NodeViewSchema = z.object({
  nodeId: NodeIdSchema,
  kind: NodeKindSchema,
  label: z.string().min(1),
  /** `user@host:port`, leaving out parts that were not set; null for the local node. */
  target: z.string().nullable(),
  state: NodeConnectionStateSchema,
  failure: NodeFailureSchema.nullable(),
  /** UTC ISO-8601 time of the next automatic attempt; null when none is planned. */
  nextAttemptAt: z.string().nullable(),
  /** UTC ISO-8601 time of the last successful session list; null before the first one. */
  sessionsReadAt: z.string().nullable()
})
export type NodeView = z.infer<typeof NodeViewSchema>

export const NodeReferenceInputSchema = z.object({ nodeId: NodeIdSchema })
export type NodeReferenceInput = z.infer<typeof NodeReferenceInputSchema>

/** Connect, disconnect and remove apply to remote nodes only; the local node fails validation. */
export const RemoteNodeReferenceInputSchema = z.object({ nodeId: RemoteNodeIdSchema })
export type RemoteNodeReferenceInput = z.infer<typeof RemoteNodeReferenceInputSchema>

/** The identity of a session in the desktop (113.a.2.9 §2). */
export const SessionRefSchema = z.object({ nodeId: NodeIdSchema, sessionId: SessionIdSchema })
export type SessionRef = z.infer<typeof SessionRefSchema>

export const LocalSessionSummarySchema = z.object({
  sessionId: SessionIdSchema,
  label: z.string().min(1),
  /** Generated short name (113.a.2.7 §5). Null until one exists; `label` already applies the display rule. */
  topicName: z.string().nullable(),
  /** First 8 characters of the id, shown muted under the label. */
  shortId: z.string().min(1),
  projectPath: z.string(),
  projectName: z.string(),
  /** UTC ISO-8601 timestamp. */
  updatedAt: z.string(),
  availability: SessionAvailabilitySchema,
  activity: SessionActivitySchema,
  /** Set only when `availability === "live"` (113.a.2.4 §5.2). */
  ownerKind: OwnerKindSchema.nullable(),
  /** The session that launched this one, when Slo recorded it (113.a.2.12). Null for a primary session. */
  parentSessionId: SessionIdSchema.nullable(),
  /** How the session was started (113.a.2.12). A helper that predates it sends no role, which reads as `primary`. */
  sessionRole: SessionRoleSchema
})
export type LocalSessionSummary = z.infer<typeof LocalSessionSummarySchema>

/** A sidebar row. Hidden rows never reach the renderer (113.a.2.3 §5.4). */
export const SidebarSessionSchema = LocalSessionSummarySchema.extend({
  /** The node the session runs on (113.a.2.9). */
  nodeId: NodeIdSchema,
  hidden: z.literal(false),
  /** Set by Electron main: only these sessions show **Stop session**. */
  hostedByThisDesktop: z.boolean()
})
export type SidebarSession = z.infer<typeof SidebarSessionSchema>

// ── History (113.a.2.1) ────────────────────────────────────────────────────────

export const DesktopEventKindSchema = z.enum([
  'user_message',
  'steering_message',
  'assistant_delta',
  'assistant_message',
  'tool_call',
  'tool_output_update',
  'tool_result',
  'run_started',
  'run_completed',
  'run_failed',
  'run_aborted',
  'workflow_update',
  'slash_command',
  'slash_command_started',
  'session_settings_changed'
])
export type DesktopEventKind = z.infer<typeof DesktopEventKindSchema>

/** How a slash command ended (113.a.2.6 §5). */
export const CommandStatusSchema = z.enum(['completed', 'refused', 'failed'])
export type CommandStatus = z.infer<typeof CommandStatusSchema>

// ── Tool file changes (114.a.2) ────────────────────────────────────────────────

/**
 * The whole edit or write of a tool call (114 §4.5), for the diff in its tool row. The helper alone decides which
 * calls carry one; it sends none for a change over 128 KiB or beyond its page budget.
 */
export const ToolFileChangeSchema = z.discriminatedUnion('operation', [
  z.object({
    operation: z.literal('edit'),
    /** As the agent wrote it: relative to the session's workdir, or absolute. */
    path: z.string().min(1),
    edits: z.array(z.object({ oldText: z.string(), newText: z.string() })).min(1)
  }),
  z.object({ operation: z.literal('write'), path: z.string().min(1), content: z.string() })
])
export type ToolFileChange = z.infer<typeof ToolFileChangeSchema>

export const HistoryEventViewSchema = z.object({
  eventId: z.string(),
  sequence: z.number().int().min(1),
  turnId: z.string().nullable(),
  iteration: z.number().int().min(0),
  kind: DesktopEventKindSchema,
  recordedAt: z.string(),
  text: z.string().nullable(),
  deltaKind: z.string().nullable(),
  blockId: z.string().nullable(),
  toolName: z.string().nullable(),
  toolCallId: z.string().nullable(),
  toolInputPreview: z.string().nullable(),
  toolOutput: z.string().nullable(),
  errorMessage: z.string().nullable(),
  channelMessageId: z.string().nullable(),
  /** `slash_command` only: the command's result text (Markdown). `text` holds the command line. */
  resultText: z.string().nullable(),
  /** `slash_command` only. */
  commandStatus: CommandStatusSchema.nullable(),
  /** `slash_command` only: a draft the composer should get back (for example `/queue edit 1`). */
  restoreDraft: z.string().nullable(),
  /** `session_settings_changed` only (113.a.2.7 §4): the values before and after the change. */
  previousModelName: z.string().nullable(),
  previousReasoningLevel: z.string().nullable(),
  modelName: z.string().nullable(),
  reasoningLevel: z.string().nullable(),
  /**
   * `tool_call` of `edit`/`write` only (114.a.2): the whole change, or null when the helper sent none. Optional so
   * views built before 114.a.2 stay valid; main always sets it. Declared here because the preload parses pages with
   * this schema and zod drops keys it does not declare.
   */
  toolFileChange: ToolFileChangeSchema.nullable().optional()
})
export type HistoryEventView = z.infer<typeof HistoryEventViewSchema>

export const HistoryPageSchema = z.object({
  sessionId: SessionIdSchema,
  events: z.array(HistoryEventViewSchema),
  /** Highest sequence seen, including skipped kinds. */
  lastSequence: z.number().int().min(0),
  revision: z.string(),
  earlierOmitted: z.boolean()
})
export type HistoryPage = z.infer<typeof HistoryPageSchema>

// ── Errors ─────────────────────────────────────────────────────────────────────

export const DesktopErrorCodeSchema = z.enum([
  // Helper wire codes (113.a.2.1 §6.1, 113.a.2.2 §6.1)
  'invalid_request',
  'unsupported_version',
  'unknown_operation',
  'frame_too_large',
  'session_not_found',
  'history_unavailable',
  'too_many_subscriptions',
  'internal_error',
  'invalid_prompt',
  'session_unavailable',
  'idempotency_conflict',
  'prompt_not_found',
  // Model and reasoning settings (113.a.2.5 §5.8)
  'model_unavailable',
  'reasoning_unsupported',
  'settings_request_not_found',
  // Provider authentication (113.a.2.8 §5, §9.5)
  'sign_in_in_progress',
  'sign_in_not_found',
  'sign_in_method_unsupported',
  'authorization_response_already_submitted',
  'credential_store_unavailable',
  // Electron main codes
  'helper_timeout',
  'helper_unavailable',
  'invalid_sender',
  'session_is_running',
  'authorization_page_unavailable',
  // Remote nodes (113.a.2.9)
  'node_not_found',
  'node_not_connected',
  'node_already_added',
  'node_limit_reached',
  'node_action_unsupported',
  // Workspace (114.a.4 §2.3): helper codes, then the main-only workspace_unsupported
  'path_invalid',
  'path_outside_worktree',
  'file_not_found',
  'not_a_file',
  'workspace_unavailable',
  'file_changed',
  'workspace_unsupported',
  // 114.a.5: workspace writes
  'file_too_large',
  'file_read_only',
  // 114.b.S: settings tab
  'user_skill_exists'
])
export type DesktopErrorCode = z.infer<typeof DesktopErrorCodeSchema>

export const DesktopErrorSchema = z.object({
  code: DesktopErrorCodeSchema,
  message: z.string()
})
export type DesktopError = z.infer<typeof DesktopErrorSchema>

/** Thrown by the preload bridge and main-process owners; carries a stable code. */
export class DesktopBridgeError extends Error {
  readonly code: DesktopErrorCode

  constructor(input: DesktopError) {
    super(input.message)
    this.name = 'DesktopBridgeError'
    this.code = input.code
  }
}

export const HistoryFollowUpdateSchema = z.object({
  kind: z.enum(['history_events', 'history_reset', 'follow_failed']),
  page: HistoryPageSchema.nullable(),
  error: DesktopErrorSchema.nullable()
})
export type HistoryFollowUpdate = z.infer<typeof HistoryFollowUpdateSchema>

export const HelperStatusSchema = z.enum(['connected', 'offline'])
export type HelperStatus = z.infer<typeof HelperStatusSchema>

// ── Prompts (113.a.2.2) ────────────────────────────────────────────────────────

export const PROMPT_TEXT_MAX_CHARS = 65_536

export const PromptReceiptStateSchema = z.enum(['queued', 'accepted', 'answered', 'cancelled'])
export type PromptReceiptState = z.infer<typeof PromptReceiptStateSchema>

export const PromptReceiptSchema = z.object({
  clientMessageId: z.string().uuid(),
  sessionId: SessionIdSchema,
  state: PromptReceiptStateSchema,
  messageIndex: z.number().int().min(1),
  cancelReason: z.string().nullable()
})
export type PromptReceipt = z.infer<typeof PromptReceiptSchema>

// ── Model and reasoning settings (113.a.2.5) ───────────────────────────────────

export const ReasoningLevelSchema = z.enum(['off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'])
export type ReasoningLevel = z.infer<typeof ReasoningLevelSchema>

/** One model the user can choose: only models whose provider is signed in are listed. */
export const ModelOptionSchema = z.object({
  modelName: z.string().min(1),
  displayName: z.string().min(1),
  provider: z.string().min(1),
  /** Empty when the model's reasoning is not adjustable. */
  reasoningLevels: z.array(ReasoningLevelSchema),
  defaultReasoningLevel: ReasoningLevelSchema
})
export type ModelOption = z.infer<typeof ModelOptionSchema>

export const SettingsSourceSchema = z.enum(['live', 'saved'])

/** What a session runs on. `source: "saved"` values come from `session.json`, so the level may be unknown. */
export const SessionSettingsSchema = z.object({
  modelName: z.string().nullable(),
  reasoningLevel: ReasoningLevelSchema.nullable(),
  source: SettingsSourceSchema,
  /** True only for a live session. */
  canChange: z.boolean()
})
export type SessionSettings = z.infer<typeof SessionSettingsSchema>

export const SettingsRequestStateSchema = z.enum(['pending', 'applied', 'refused', 'superseded', 'cancelled'])
export type SettingsRequestState = z.infer<typeof SettingsRequestStateSchema>

export const SettingsReceiptSchema = z.object({
  clientRequestId: z.string().uuid(),
  sessionId: SessionIdSchema,
  state: SettingsRequestStateSchema,
  /** Set for `refused`: Slo's reason. */
  outcomeMessage: z.string().nullable()
})
export type SettingsReceipt = z.infer<typeof SettingsReceiptSchema>

// ── Slash commands (114.b.P) ───────────────────────────────────────────────────

/** How a command takes its argument, from the TUI registry (`SlashArgumentMode`). */
export const SlashArgumentModeSchema = z.enum(['none', 'free_text', 'enumerated'])
export type SlashArgumentMode = z.infer<typeof SlashArgumentModeSchema>

/**
 * One slash command of a node's Slo, as its helper lists it from the TUI registry. The composer's
 * autocomplete and command menu offer it; running it stays the job of 113.a.2.6.
 */
export const SlashCommandSchema = z.object({
  /** Canonical name without the leading slash. */
  name: z.string().min(1),
  description: z.string(),
  /** Other names that run the same command, such as `q` for `exit`. */
  aliases: z.array(z.string()),
  argumentMode: SlashArgumentModeSchema,
  /** Null when the command takes no argument. */
  usage: z.string().nullable(),
  argumentHint: z.string().nullable(),
  /** Whole argument strings the command accepts, in menu order. Empty for free text or session-dependent arguments. */
  argumentChoices: z.array(z.string())
})
export type SlashCommand = z.infer<typeof SlashCommandSchema>

// ── Provider authentication (113.a.2.8) ────────────────────────────────────────

export const ProviderIdSchema = z.enum(['anthropic', 'openai', 'kimi_for_coding', 'openrouter'])
export type ProviderId = z.infer<typeof ProviderIdSchema>
export const SignInMethodSchema = z.enum(['browser_authorization', 'device_authorization', 'api_key'])
export type SignInMethod = z.infer<typeof SignInMethodSchema>
export const AuthenticationStateSchema = z.enum(['signed_in', 'signed_out', 'expired'])
export const CredentialSourceSchema = z.enum(['environment', 'store', 'legacy'])
export const CredentialKindSchema = z.enum(['api_key', 'oauth'])

export const ProviderAuthenticationSchema = z.object({
  provider: ProviderIdSchema,
  displayName: z.string().min(1),
  methods: z.array(SignInMethodSchema).min(1),
  state: AuthenticationStateSchema,
  source: CredentialSourceSchema.nullable(),
  authType: CredentialKindSchema.nullable(),
  subject: z.string().nullable(),
  /** UTC ISO-8601. */
  expiresAt: z.string().nullable(),
  notice: z.string().nullable()
})
export type ProviderAuthentication = z.infer<typeof ProviderAuthenticationSchema>

export const SignInStageSchema = z.enum(['browser_authorization', 'device_authorization', 'callback_unavailable',
  'verifying', 'succeeded', 'failed'])
export type SignInStage = z.infer<typeof SignInStageSchema>
export const SignInFailureCodeSchema = z.enum(['state_mismatch', 'callback_port_in_use', 'device_unsupported',
  'device_expired', 'device_denied', 'device_failed', 'token_rejected', 'attempt_expired', 'timed_out',
  'sign_in_failed', 'openrouter_not_verified', 'credential_store_unavailable', 'helper_unavailable'])
export type SignInFailureCode = z.infer<typeof SignInFailureCodeSchema>

/** Main → renderer. Never carries the browser authorize URL; `hasAuthorizationPage` says main holds a page. */
export const ProviderSignInUpdateSchema = z.object({
  attemptId: z.string().uuid(),
  provider: ProviderIdSchema,
  method: SignInMethodSchema,
  stage: SignInStageSchema,
  hasAuthorizationPage: z.boolean(),
  redirectUri: z.string().nullable(),
  userCode: z.string().nullable(),
  verificationUri: z.string().nullable(),
  expiresInSeconds: z.number().int().positive().nullable(),
  subject: z.string().nullable(),
  message: z.string().nullable(),
  failureCode: SignInFailureCodeSchema.nullable()
})
export type ProviderSignInUpdate = z.infer<typeof ProviderSignInUpdateSchema>

export const API_KEY_MAX_CHARS = 4096
export const AUTHORIZATION_RESPONSE_MAX_CHARS = 8192

const SignInAttemptIdSchema = z.string().uuid()
export const StartProviderSignInInputSchema = z.discriminatedUnion('method', [
  z.object({
    attemptId: SignInAttemptIdSchema,
    provider: ProviderIdSchema,
    method: z.literal('api_key'),
    apiKey: z.string().max(API_KEY_MAX_CHARS).refine((key) => key.trim() !== '', { message: 'API key is required.' })
  }).strict(),
  z.object({ attemptId: SignInAttemptIdSchema, provider: ProviderIdSchema, method: z.literal('browser_authorization') }).strict(),
  z.object({ attemptId: SignInAttemptIdSchema, provider: ProviderIdSchema, method: z.literal('device_authorization') }).strict()
])
export type StartProviderSignInInput = z.infer<typeof StartProviderSignInInputSchema>

export const SubmitAuthorizationResponseInputSchema = z.object({
  attemptId: SignInAttemptIdSchema,
  authorizationResponse: z.string().min(1).max(AUTHORIZATION_RESPONSE_MAX_CHARS)
})
export type SubmitAuthorizationResponseInput = z.infer<typeof SubmitAuthorizationResponseInputSchema>

export const ProviderSignInReferenceInputSchema = z.object({ attemptId: SignInAttemptIdSchema })
export type ProviderSignInReferenceInput = z.infer<typeof ProviderSignInReferenceInputSchema>

// ── Preferences (113.a.2.3) ────────────────────────────────────────────────────

export const SIDEBAR_WIDTH_DEFAULT_PX = 300
export const SIDEBAR_WIDTH_MIN_PX = 240
export const SIDEBAR_WIDTH_MAX_PX = 480

/** Rounds a width to whole CSS pixels and clamps it into the sidebar range. Out-of-range widths are adjusted, not rejected. */
export function clampSidebarWidthPx({ widthPx }: { readonly widthPx: number }): number {
  return Math.min(SIDEBAR_WIDTH_MAX_PX, Math.max(SIDEBAR_WIDTH_MIN_PX, Math.round(widthPx)))
}

export const DesktopPreferencesSchema = z.object({
  selectedSessionId: SessionIdSchema.nullable(),
  sidebarWidthPx: z.number().int()
})
export type DesktopPreferences = z.infer<typeof DesktopPreferencesSchema>

// ── Session hosts (113.a.2.4) ──────────────────────────────────────────────────

export const HostStartResultSchema = z.discriminatedUnion('outcome', [
  z.object({ outcome: z.literal('ready'), sessionId: SessionIdSchema }),
  z.object({ outcome: z.literal('owned_elsewhere'), sessionId: SessionIdSchema }),
  z.object({ outcome: z.literal('cancelled') }),
  z.object({ outcome: z.literal('failed'), code: z.string(), message: z.string() })
])
/** `cancelled` is returned by `startSession` when the user closes the folder picker. */
export type HostStartResult = z.infer<typeof HostStartResultSchema>

export const HostStoppedNoticeSchema = z.object({
  sessionId: SessionIdSchema,
  reason: z.string()
})
export type HostStoppedNotice = z.infer<typeof HostStoppedNoticeSchema>

// ── Bridge inputs (validated in main for every invoke) ─────────────────────────

export const ReadSessionHistoryInputSchema = z.object({
  sessionId: SessionIdSchema,
  afterSequence: z.number().int().min(0),
  /** The session's node (113.a.2.9 §6). Absent means the local node. */
  nodeId: NodeIdSchema.optional()
})
export type ReadSessionHistoryInput = z.infer<typeof ReadSessionHistoryInputSchema>

/**
 * `revision` is the revision of the page that supplied `afterSequence`. When the log was rewritten
 * after that page was read, the helper's first follow tick is a `history_reset`. Omitted when the
 * caller has no page revision, such as a reconnect.
 */
export const FollowSessionHistoryInputSchema = ReadSessionHistoryInputSchema.extend({
  revision: z.string().min(1).optional()
})
export type FollowSessionHistoryInput = z.infer<typeof FollowSessionHistoryInputSchema>

export const FollowStartedSchema = z.object({ subscriptionId: z.string().uuid() })
export type FollowStarted = z.infer<typeof FollowStartedSchema>

export const StopFollowingInputSchema = FollowStartedSchema
export type StopFollowingInput = z.infer<typeof StopFollowingInputSchema>

/** Main → renderer event payload for one follow subscription. */
export const FollowUpdateNoticeSchema = z.object({
  subscriptionId: z.string().uuid(),
  update: HistoryFollowUpdateSchema
})
export type FollowUpdateNotice = z.infer<typeof FollowUpdateNoticeSchema>

export const SendPromptInputSchema = z.object({
  sessionId: SessionIdSchema,
  clientMessageId: z.string().uuid(),
  text: z.string().min(1).max(PROMPT_TEXT_MAX_CHARS),
  /** The session's node (113.a.2.9 §6). Absent means the local node. */
  nodeId: NodeIdSchema.optional()
})
export type SendPromptInput = z.infer<typeof SendPromptInputSchema>

export const GetPromptReceiptInputSchema = z.object({
  clientMessageId: z.string().uuid(),
  /** The session's node (113.a.2.9 §6). Absent means the local node. */
  nodeId: NodeIdSchema.optional()
})
export type GetPromptReceiptInput = z.infer<typeof GetPromptReceiptInputSchema>

/** At least one of `modelName` and `reasoningLevel` must be set. */
export const RequestSessionSettingsInputSchema = z
  .object({
    sessionId: SessionIdSchema,
    clientRequestId: z.string().uuid(),
    modelName: z.string().min(1).optional(),
    reasoningLevel: ReasoningLevelSchema.optional(),
    /** The session's node (113.a.2.9 §6). Absent means the local node. */
    nodeId: NodeIdSchema.optional()
  })
  .refine((input) => input.modelName !== undefined || input.reasoningLevel !== undefined, {
    message: 'A settings request must change the model, the reasoning level, or both.'
  })
export type RequestSessionSettingsInput = z.infer<typeof RequestSessionSettingsInputSchema>

export const GetSettingsReceiptInputSchema = z.object({
  clientRequestId: z.string().uuid(),
  /** The session's node (113.a.2.9 §6). Absent means the local node. */
  nodeId: NodeIdSchema.optional()
})
export type GetSettingsReceiptInput = z.infer<typeof GetSettingsReceiptInputSchema>

export const SessionReferenceInputSchema = z.object({
  sessionId: SessionIdSchema,
  /** The session's node (113.a.2.9 §6). Absent means the local node. */
  nodeId: NodeIdSchema.optional()
})
export type SessionReferenceInput = z.infer<typeof SessionReferenceInputSchema>

/**
 * The longest text `copyText` accepts, in UTF-8 bytes (113.a.2.7 §6). 2 MiB, the size of the largest helper
 * frame (`MAX_FRAME_BYTES`), so any code block or diff the chat can show can be copied (113.a.2.10 §4).
 */
export const COPY_TEXT_MAX_BYTES = 2_097_152

export const CopyTextInputSchema = z.object({
  text: z.string().refine((text) => new TextEncoder().encode(text).length <= COPY_TEXT_MAX_BYTES, {
    message: `Text to copy must be at most ${COPY_TEXT_MAX_BYTES} bytes.`
  })
})
export type CopyTextInput = z.infer<typeof CopyTextInputSchema>

export const PreferencesUpdateSchema = z.object({
  selectedSessionId: SessionIdSchema.nullable().optional(),
  sidebarWidthPx: z.number().optional()
})
export type PreferencesUpdate = z.infer<typeof PreferencesUpdateSchema>

// ── Workspace (114) ───────────────────────────────────────────────────────────
// The editor's file access (114.a.4 §6.2). The helper confines every path to the session's worktree;
// these schemas only check shape. 114.a.5 and 114.a.6 add their lines under this header, marked `// 114.a.N`.

export const WORKSPACE_PATH_MAX_CHARS = 4_096
/** Open limit: larger files open read-only, first 5 MiB (code-editor.md §3). */
export const WORKSPACE_OPEN_MAX_BYTES = 5_242_880
/** Edit and save limit: one helper frame carries a write (decision D5). */
export const WORKSPACE_EDIT_MAX_BYTES = 1_048_576
/** Raw bytes per read chunk. Base64 of this is under 1 MiB, well inside a 2 MiB frame. */
export const WORKSPACE_READ_CHUNK_BYTES = 786_432
/** Paths one stat may ask about. */
export const WORKSPACE_STAT_MAX_PATHS = 32

export const ReadOnlyReasonSchema = z.enum(['binary', 'not_utf8', 'over_edit_limit', 'truncated_at_open_limit'])
export type ReadOnlyReason = z.infer<typeof ReadOnlyReasonSchema>

export const LineEndingSchema = z.enum(['lf', 'crlf', 'mixed', 'none'])
export type LineEnding = z.infer<typeof LineEndingSchema>

/** What stat says about a file. `mtimeNs` is decimal text: nanoseconds since the epoch exceed 2^53. */
export const FileStampSchema = z.object({
  mtimeNs: z.string().regex(/^\d+$/),
  sizeBytes: z.number().int().min(0)
})
export type FileStamp = z.infer<typeof FileStampSchema>

/** Identifies the file as it was on disk. `sha256` is of the bytes read, up to the open limit. */
export const FileVersionSchema = FileStampSchema.extend({
  sha256: z.string().regex(/^[0-9a-f]{64}$/)
})
export type FileVersion = z.infer<typeof FileVersionSchema>

/** A path as the user or the agent wrote it: relative to the worktree, or absolute inside it. */
export const WorkspacePathSchema = z
  .string()
  .min(1)
  .max(WORKSPACE_PATH_MAX_CHARS)
  .refine((path: string): boolean => !/[\u0000-\u001f]/.test(path), { message: 'A path may not contain control characters.' })

export const WorkspacePathInputSchema = z.object({
  sessionId: SessionIdSchema,
  nodeId: NodeIdSchema.optional(),
  path: WorkspacePathSchema
})
export type WorkspacePathInput = z.infer<typeof WorkspacePathInputSchema>

export const WorkspaceDirectoryInputSchema = z.object({
  sessionId: SessionIdSchema,
  nodeId: NodeIdSchema.optional(),
  /** Relative to the worktree; '' is the worktree itself. */
  directory: z.union([z.literal(''), WorkspacePathSchema])
})
export type WorkspaceDirectoryInput = z.infer<typeof WorkspaceDirectoryInputSchema>

export const StatWorkspacePathsInputSchema = z.object({
  sessionId: SessionIdSchema,
  nodeId: NodeIdSchema.optional(),
  paths: z.array(WorkspacePathSchema).min(1).max(WORKSPACE_STAT_MAX_PATHS)
})
export type StatWorkspacePathsInput = z.infer<typeof StatWorkspacePathsInputSchema>

export const WorkspaceEntrySchema = z.object({
  name: z.string().min(1),
  /** Posix path relative to the worktree root. */
  path: z.string(),
  kind: z.enum(['file', 'directory']),
  sizeBytes: z.number().int().min(0).nullable(),
  isSymlink: z.boolean()
})
export type WorkspaceEntry = z.infer<typeof WorkspaceEntrySchema>

/** One path of a stat batch. One failed path does not fail the batch. */
export const WorkspaceStatItemSchema = z.object({
  path: z.string(),
  outcome: z.enum(['ok', 'error']),
  entry: WorkspaceEntrySchema.nullable(),
  stamp: FileStampSchema.nullable(),
  error: DesktopErrorSchema.nullable()
})
export type WorkspaceStatItem = z.infer<typeof WorkspaceStatItemSchema>

export const WorkspaceDirectoryListingSchema = z.object({
  directory: z.string(),
  entries: z.array(WorkspaceEntrySchema),
  /** True when the entry limit (2,000) or the helper's walk deadline stopped the scan. */
  truncated: z.boolean()
})
export type WorkspaceDirectoryListing = z.infer<typeof WorkspaceDirectoryListingSchema>

/** The quick-open index: every file of the worktree, gitignore-aware and bounded. */
export const WorkspaceFileIndexSchema = z.object({
  paths: z.array(z.string()),
  truncated: z.boolean()
})
export type WorkspaceFileIndex = z.infer<typeof WorkspaceFileIndexSchema>

export const WorkspaceFileSchema = z.object({
  /** Normalised, relative, posix. Two spellings of one file have the same `path`. */
  path: z.string(),
  /** '' for a binary file. */
  text: z.string(),
  version: FileVersionSchema,
  totalBytes: z.number().int().min(0),
  isEditable: z.boolean(),
  readOnlyReason: ReadOnlyReasonSchema.nullable(),
  lineEnding: LineEndingSchema
})
export type WorkspaceFile = z.infer<typeof WorkspaceFileSchema>

// 114.a.5
/** What a write requires of the file it replaces. There is no blind overwrite (D13). */
export const WritePreconditionSchema = z.enum(['version_matches', 'must_not_exist'])
export type WritePrecondition = z.infer<typeof WritePreconditionSchema>

/** One save: the whole text and the exact version it replaces, or `must_not_exist` for a new (or deleted) file. */
export const WriteWorkspaceFileInputSchema = z
  .object({
    sessionId: SessionIdSchema,
    nodeId: NodeIdSchema.optional(),
    path: WorkspacePathSchema,
    /** Whole file text. Its UTF-8 length must be at most WORKSPACE_EDIT_MAX_BYTES, so one helper frame carries it. */
    text: z
      .string()
      .refine((text: string): boolean => new TextEncoder().encode(text).length <= WORKSPACE_EDIT_MAX_BYTES, { message: 'The text is larger than 1 MiB.' }),
    precondition: WritePreconditionSchema,
    expectedVersion: FileVersionSchema.optional()
  })
  .refine((input): boolean => input.precondition !== 'version_matches' || input.expectedVersion !== undefined, {
    message: 'version_matches needs expectedVersion.'
  })
export type WriteWorkspaceFileInput = z.infer<typeof WriteWorkspaceFileInputSchema>

// 114.a.6
export const HeadTextReasonSchema = z.enum(['not_a_repository', 'over_limit'])
export type HeadTextReason = z.infer<typeof HeadTextReasonSchema>

/** The committed (HEAD) version of one file, for the diff editor. `text` is null when absent, binary or over 1 MiB. */
export const WorkspaceHeadTextSchema = z.object({
  /** Normalised, relative, posix. */
  path: z.string(),
  /** False for an untracked or new file, an unborn HEAD, or a worktree outside any repository (`reason`). */
  existsInHead: z.boolean(),
  /** The HEAD bytes decoded as UTF-8 (invalid bytes become U+FFFD). */
  text: z.string().nullable(),
  isBinary: z.boolean(),
  reason: HeadTextReasonSchema.nullable()
})
export type WorkspaceHeadText = z.infer<typeof WorkspaceHeadTextSchema>

// 114.b.E
/** How a file differs from HEAD: `added` is staged new, `untracked` is new and not staged. */
export const WorkingTreeChangeSchema = z.enum(['modified', 'added', 'deleted', 'untracked'])
export type WorkingTreeChange = z.infer<typeof WorkingTreeChangeSchema>

/** One file of the worktree that differs from HEAD. */
export const WorkspaceChangedFileSchema = z.object({
  /** Posix path relative to the worktree. */
  path: z.string(),
  change: WorkingTreeChangeSchema
})
export type WorkspaceChangedFile = z.infer<typeof WorkspaceChangedFileSchema>

/** The worktree's branch and its changed files (the editor's header, explorer markers and Changes list). */
export const WorkspaceGitStatusSchema = z.object({
  /** False when git is missing on the node or the worktree is in no repository; then nothing else is set. */
  isRepository: z.boolean(),
  /** The checked-out branch; null for a detached HEAD or no repository. */
  branch: z.string().nullable(),
  /** In git's order; at most 2,000 (`truncated` when cut). */
  changes: z.array(WorkspaceChangedFileSchema),
  truncated: z.boolean()
})
export type WorkspaceGitStatus = z.infer<typeof WorkspaceGitStatusSchema>

/** IPC channels of the workspace (114.a.4 §6.4). Spread into {@link IpcChannel}. */
export const WorkspaceIpcChannel = {
  statWorkspacePaths: 'slo:workspace:stat',
  listWorkspaceDirectory: 'slo:workspace:list',
  listWorkspaceFiles: 'slo:workspace:list-files',
  readWorkspaceFile: 'slo:workspace:read-file',
  // 114.a.5
  writeWorkspaceFile: 'slo:workspace:write-file',
  // 114.a.6
  readWorkspaceHeadText: 'slo:workspace:head-text',
  // 114.b.E
  readWorkspaceGitStatus: 'slo:workspace:git-status'
} as const

/** The workspace methods of the renderer bridge (114.a.4 §6.4). Every request names the session whose worktree confines it. */
export interface WorkspaceBridge {
  statWorkspacePaths(input: StatWorkspacePathsInput): Promise<WorkspaceStatItem[]>
  listWorkspaceDirectory(input: WorkspaceDirectoryInput): Promise<WorkspaceDirectoryListing>
  listWorkspaceFiles(input: SessionReferenceInput): Promise<WorkspaceFileIndex>
  /** Reads the whole file (up to 5 MiB) in chunks in main; the renderer sees one result. */
  readWorkspaceFile(input: WorkspacePathInput): Promise<WorkspaceFile>
  // 114.a.5
  /**
   * Saves the whole text if the file is still `expectedVersion` (or absent, for `must_not_exist`) and returns the
   * new version. Fails with `file_changed` otherwise; a save that timed out is verified in main, never resent.
   */
  writeWorkspaceFile(input: WriteWorkspaceFileInput): Promise<FileVersion>
  // 114.a.6
  /** The file as HEAD has it (the left side of "Open diff in editor"). The path may be deleted on disk. */
  readWorkspaceHeadText(input: WorkspacePathInput): Promise<WorkspaceHeadText>
  // 114.b.E
  /** The worktree's branch and the files that differ from HEAD. A worktree without git answers `isRepository: false`. */
  readWorkspaceGitStatus(input: SessionReferenceInput): Promise<WorkspaceGitStatus>
}

// ── Settings tab (114.b.S) ────────────────────────────────────────────────────
// Saved Slo settings and user skills of one node (114.b.S §4.5). The helper owns every rule (catalog, values,
// confinement); these schemas check shape. A secret's value is never in a view; only a reveal carries it.

/** How a setting's value is read: an absolute path, text, a secret, a whole number, a number > 0, 0/1, or a listed word. */
export const SloSettingKindSchema = z.enum(['path', 'text', 'secret', 'integer', 'number', 'flag', 'choice'])
export type SloSettingKind = z.infer<typeof SloSettingKindSchema>

/** Longest value a setting may hold (the helper's `SETTING_VALUE_MAX_CHARS`). */
export const SLO_SETTING_VALUE_MAX_CHARS = 4_096
/** Most changes one save may carry. */
export const SLO_SETTINGS_CHANGES_MAX = 100

const SloSettingRevisionSchema = z.string().regex(/^[0-9a-f]{64}$/)
const SloSettingNameSchema = z.string().regex(/^[A-Z][A-Z0-9_]{0,127}$/)

/** One setting as the page shows it. `savedValue` and `environmentValue` are null for a secret. */
export const SloSettingSchema = z.object({
  name: z.string(),
  label: z.string(),
  group: z.string(),
  description: z.string(),
  kind: SloSettingKindSchema,
  choices: z.array(z.string()),
  defaultHint: z.string(),
  isSecret: z.boolean(),
  savedValue: z.string().nullable(),
  hasSavedValue: z.boolean(),
  /** What the helper's own environment sets; it wins over the saved value where both exist. */
  environmentValue: z.string().nullable(),
  isSetByEnvironment: z.boolean()
})
export type SloSetting = z.infer<typeof SloSettingSchema>

export const SloSettingsViewSchema = z.object({
  /** The node's settings file, shown to the user. */
  settingsFile: z.string(),
  /** sha256 of the file; null when there is none. A save names it, so a hand edit in between is a conflict. */
  revision: SloSettingRevisionSchema.nullable(),
  settings: z.array(SloSettingSchema)
})
export type SloSettingsView = z.infer<typeof SloSettingsViewSchema>

/** One change of a save: a new value, or null to remove the saved value (back to Slo's default). */
export const SloSettingChangeSchema = z.object({
  name: SloSettingNameSchema,
  value: z.string().max(SLO_SETTING_VALUE_MAX_CHARS).nullable()
})
export type SloSettingChange = z.infer<typeof SloSettingChangeSchema>

/** Settings and skills of one node; an absent node is the local one. */
export const SettingsNodeInputSchema = z.object({ nodeId: NodeIdSchema.optional() })
export type SettingsNodeInput = z.infer<typeof SettingsNodeInputSchema>

export const SaveSloSettingsInputSchema = z.object({
  nodeId: NodeIdSchema.optional(),
  revision: SloSettingRevisionSchema.nullable(),
  changes: z.array(SloSettingChangeSchema).min(1).max(SLO_SETTINGS_CHANGES_MAX)
})
export type SaveSloSettingsInput = z.infer<typeof SaveSloSettingsInputSchema>

export const RevealSloSettingInputSchema = z.object({ nodeId: NodeIdSchema.optional(), name: SloSettingNameSchema })
export type RevealSloSettingInput = z.infer<typeof RevealSloSettingInputSchema>

/** One user skill: its folder (`slug`), its SKILL.md, and the name and description of its front matter. */
export const UserSkillSummarySchema = z.object({
  slug: z.string(),
  path: z.string(),
  name: z.string(),
  description: z.string()
})
export type UserSkillSummary = z.infer<typeof UserSkillSummarySchema>

export const UserSkillListSchema = z.object({
  /** The user skills folder on the node, shown to the user. */
  folder: z.string(),
  skills: z.array(UserSkillSummarySchema),
  /** True when the 500-skill limit or the helper's walk deadline stopped the scan. */
  truncated: z.boolean()
})
export type UserSkillList = z.infer<typeof UserSkillListSchema>

/** Kebab-case, as the create-user-skill skill prescribes: one folder name, no slash or dot. */
export const UserSkillSlugSchema = z.string().max(64).regex(/^[a-z0-9]+(?:-[a-z0-9]+)*$/)

export const CreateUserSkillInputSchema = z.object({
  nodeId: NodeIdSchema.optional(),
  slug: UserSkillSlugSchema,
  description: z
    .string()
    .min(1)
    .max(300)
    .refine((description: string): boolean => !/[\u0000-\u001f\u007f]/.test(description), { message: 'The description must be one line.' })
})
export type CreateUserSkillInput = z.infer<typeof CreateUserSkillInputSchema>

export const UserSkillCreatedSchema = z.object({ path: z.string(), version: FileVersionSchema })
export type UserSkillCreated = z.infer<typeof UserSkillCreatedSchema>

/** The skill editor's file inputs: the workspace inputs with the user skills folder in place of a session. */
export const UserSkillPathInputSchema = WorkspacePathInputSchema.omit({ sessionId: true })
export type UserSkillPathInput = z.infer<typeof UserSkillPathInputSchema>

export const UserSkillDirectoryInputSchema = WorkspaceDirectoryInputSchema.omit({ sessionId: true })
export type UserSkillDirectoryInput = z.infer<typeof UserSkillDirectoryInputSchema>

export const StatUserSkillPathsInputSchema = StatWorkspacePathsInputSchema.omit({ sessionId: true })
export type StatUserSkillPathsInput = z.infer<typeof StatUserSkillPathsInputSchema>

export const WriteUserSkillFileInputSchema = WriteWorkspaceFileInputSchema.innerType()
  .omit({ sessionId: true })
  .refine((input): boolean => input.precondition !== 'version_matches' || input.expectedVersion !== undefined, {
    message: 'version_matches needs expectedVersion.'
  })
export type WriteUserSkillFileInput = z.infer<typeof WriteUserSkillFileInputSchema>

// 114.b.S2
// The SLO.md tabs: a node's `~/.slo/SLO.md` (read first in every prompt) and `~/.slo/ALWAYS_FOLLOW.md` (read last).
// The helper confines every request to these two files; the path enum only checks shape early.

/** The two instruction files the tabs edit, relative to the node's `~/.slo`. */
export const SloInstructionPathSchema = z.enum(['SLO.md', 'ALWAYS_FOLLOW.md'])
export type SloInstructionPath = z.infer<typeof SloInstructionPathSchema>

/** How Slo reads a file: `global` first in every prompt, `always_follow` last. */
export const SloInstructionRoleSchema = z.enum(['global', 'always_follow'])
export type SloInstructionRole = z.infer<typeof SloInstructionRoleSchema>

export const SloInstructionDocumentSchema = z.object({
  path: SloInstructionPathSchema,
  role: SloInstructionRoleSchema,
  /** A blank file exists, but Slo skips it. */
  exists: z.boolean()
})
export type SloInstructionDocument = z.infer<typeof SloInstructionDocumentSchema>

export const SloInstructionListSchema = z.object({
  /** The node's `~/.slo`, shown to the user. */
  folder: z.string(),
  /** SLO.md first, then ALWAYS_FOLLOW.md. */
  documents: z.array(SloInstructionDocumentSchema)
})
export type SloInstructionList = z.infer<typeof SloInstructionListSchema>

export const SloInstructionPathInputSchema = z.object({ nodeId: NodeIdSchema.optional(), path: SloInstructionPathSchema })
export type SloInstructionPathInput = z.infer<typeof SloInstructionPathInputSchema>

export const StatSloInstructionPathsInputSchema = z.object({
  nodeId: NodeIdSchema.optional(),
  paths: z.array(SloInstructionPathSchema).min(1).max(SloInstructionPathSchema.options.length)
})
export type StatSloInstructionPathsInput = z.infer<typeof StatSloInstructionPathsInputSchema>

export const WriteSloInstructionFileInputSchema = WriteWorkspaceFileInputSchema.innerType()
  .omit({ sessionId: true })
  .extend({ path: SloInstructionPathSchema })
  .refine((input): boolean => input.precondition !== 'version_matches' || input.expectedVersion !== undefined, {
    message: 'version_matches needs expectedVersion.'
  })
export type WriteSloInstructionFileInput = z.infer<typeof WriteSloInstructionFileInputSchema>

/** IPC channels of the settings tab (114.b.S §5.3). Spread into {@link IpcChannel}. */
export const SettingsIpcChannel = {
  readSloSettings: 'slo:slo-settings:read',
  saveSloSettings: 'slo:slo-settings:save',
  revealSloSetting: 'slo:slo-settings:reveal',
  listUserSkills: 'slo:user-skills:list',
  createUserSkill: 'slo:user-skills:create',
  statUserSkillPaths: 'slo:user-skills:stat',
  listUserSkillDirectory: 'slo:user-skills:list-directory',
  listUserSkillFiles: 'slo:user-skills:list-files',
  readUserSkillFile: 'slo:user-skills:read-file',
  writeUserSkillFile: 'slo:user-skills:write-file',
  // 114.b.S2
  listSloInstructions: 'slo:slo-instructions:list',
  statSloInstructionPaths: 'slo:slo-instructions:stat',
  readSloInstructionFile: 'slo:slo-instructions:read-file',
  writeSloInstructionFile: 'slo:slo-instructions:write-file'
} as const

/** The settings tab's methods of the renderer bridge (114.b.S §5.3). Each request goes to the named node's helper. */
export interface SettingsBridge {
  readSloSettings(input: SettingsNodeInput): Promise<SloSettingsView>
  /** Saves when the file is still `revision`; `file_changed` otherwise. Resolves with the view after the save. */
  saveSloSettings(input: SaveSloSettingsInput): Promise<SloSettingsView>
  /** The saved value of one setting (a secret's Show). Null when nothing is saved. */
  revealSloSetting(input: RevealSloSettingInput): Promise<string | null>
  listUserSkills(input: SettingsNodeInput): Promise<UserSkillList>
  /** Creates `<slug>/SKILL.md` from the template; `user_skill_exists` when the slug has one. */
  createUserSkill(input: CreateUserSkillInput): Promise<UserSkillCreated>
  statUserSkillPaths(input: StatUserSkillPathsInput): Promise<WorkspaceStatItem[]>
  listUserSkillDirectory(input: UserSkillDirectoryInput): Promise<WorkspaceDirectoryListing>
  listUserSkillFiles(input: SettingsNodeInput): Promise<WorkspaceFileIndex>
  readUserSkillFile(input: UserSkillPathInput): Promise<WorkspaceFile>
  writeUserSkillFile(input: WriteUserSkillFileInput): Promise<FileVersion>
  // 114.b.S2
  listSloInstructions(input: SettingsNodeInput): Promise<SloInstructionList>
  statSloInstructionPaths(input: StatSloInstructionPathsInput): Promise<WorkspaceStatItem[]>
  readSloInstructionFile(input: SloInstructionPathInput): Promise<WorkspaceFile>
  /** Saves the whole text against `expectedVersion`, or creates the file with `must_not_exist`. */
  writeSloInstructionFile(input: WriteSloInstructionFileInput): Promise<FileVersion>
}

// ── IPC envelope ───────────────────────────────────────────────────────────────

/**
 * Every `ipcMain.handle` returns this envelope instead of throwing, because Electron
 * flattens thrown errors into a string. The preload unwraps it and throws
 * `DesktopBridgeError` with the original code.
 */
export type BridgeResult<TValue> = { ok: true; value: TValue } | { ok: false; error: DesktopError }

export const BridgeFailureSchema = z.object({ ok: z.literal(false), error: DesktopErrorSchema })

/** IPC channel names. Main and preload import these; no string literals elsewhere. */
export const IpcChannel = {
  listSessions: 'slo:sessions:list',
  readSessionHistory: 'slo:history:read',
  followSessionHistory: 'slo:history:follow',
  stopFollowing: 'slo:history:stop-following',
  followUpdate: 'slo:history:update', // main → renderer
  reconnect: 'slo:helper:reconnect',
  helperStatus: 'slo:helper:status', // main → renderer
  sendPrompt: 'slo:prompts:send',
  getPromptReceipt: 'slo:prompts:receipt',
  listModels: 'slo:models:list',
  getSessionSettings: 'slo:settings:get',
  requestSessionSettings: 'slo:settings:request',
  getSettingsReceipt: 'slo:settings:receipt',
  hideSession: 'slo:catalog:hide-session',
  getPreferences: 'slo:catalog:get-preferences',
  savePreferences: 'slo:catalog:save-preferences',
  listHiddenSessions: 'slo:catalog:list-hidden-sessions',
  unhideSession: 'slo:catalog:unhide-session',
  startSession: 'slo:hosts:start',
  resumeSession: 'slo:hosts:resume',
  stopSession: 'slo:hosts:stop',
  hostStopped: 'slo:hosts:stopped', // main → renderer
  listNodes: 'slo:nodes:list',
  addRemoteNode: 'slo:nodes:add',
  removeRemoteNode: 'slo:nodes:remove',
  connectRemoteNode: 'slo:nodes:connect',
  disconnectRemoteNode: 'slo:nodes:disconnect',
  nodeStatus: 'slo:nodes:status', // main → renderer
  copyText: 'slo:clipboard:copy',
  // 113.a.2.8
  listProviderAuthentications: 'slo:auth:list',
  startProviderSignIn: 'slo:auth:start',
  submitAuthorizationResponse: 'slo:auth:submit-response',
  cancelProviderSignIn: 'slo:auth:cancel',
  openAuthorizationPage: 'slo:auth:open-page',
  copyAuthorizationLink: 'slo:auth:copy-link',
  providerSignInUpdate: 'slo:auth:update', // main → renderer
  // 114.b.P
  listSlashCommands: 'slo:commands:list',
  // 114.a.4
  ...WorkspaceIpcChannel,
  // 114.b.S
  ...SettingsIpcChannel
} as const
export type IpcChannelName = (typeof IpcChannel)[keyof typeof IpcChannel]

// ── The bridge the renderer uses ───────────────────────────────────────────────

/** The renderer-side bridge. Built by `createDesktopBridge` over `SloDesktopPreloadBridge`. */
export interface SloDesktopBridge extends WorkspaceBridge, SettingsBridge {
  // 113.a.2.1
  listSessions(): Promise<SidebarSession[]>
  readSessionHistory(input: ReadSessionHistoryInput): Promise<HistoryPage>
  /** Resolves to an unsubscribe function once the helper accepted the subscription. */
  followSessionHistory(
    input: FollowSessionHistoryInput & { onUpdate: (update: HistoryFollowUpdate) => void }
  ): Promise<() => void>
  reconnect(): Promise<void>
  onHelperStatus(listener: (status: HelperStatus) => void): () => void
  // 113.a.2.2
  sendPrompt(input: SendPromptInput): Promise<PromptReceipt>
  getPromptReceipt(input: GetPromptReceiptInput): Promise<PromptReceipt>
  // 113.a.2.5
  listModels(input?: NodeReferenceInput): Promise<ModelOption[]>
  getSessionSettings(input: SessionReferenceInput): Promise<SessionSettings>
  requestSessionSettings(input: RequestSessionSettingsInput): Promise<SettingsReceipt>
  getSettingsReceipt(input: GetSettingsReceiptInput): Promise<SettingsReceipt>
  // 113.a.2.3
  hideSession(input: SessionReferenceInput): Promise<void>
  getPreferences(): Promise<DesktopPreferences>
  savePreferences(input: PreferencesUpdate): Promise<DesktopPreferences>
  /** Hidden, still-stopped local sessions for Settings › Sessions (114.b.S); not sidebar rows. */
  listHiddenSessions(): Promise<LocalSessionSummary[]>
  unhideSession(input: SessionReferenceInput): Promise<void>
  // 113.a.2.4
  /** Opens the folder picker in main; the renderer never supplies a path. */
  startSession(): Promise<HostStartResult>
  resumeSession(input: SessionReferenceInput): Promise<HostStartResult>
  stopSession(input: SessionReferenceInput): Promise<void>
  onHostStopped(listener: (notice: HostStoppedNotice) => void): () => void
  // 113.a.2.7
  /** Puts text on the system clipboard through main; the sandboxed renderer cannot. At most 2 MiB ({@link COPY_TEXT_MAX_BYTES}). */
  copyText(input: CopyTextInput): Promise<void>
  // 113.a.2.9
  /** The local node first, then remote nodes by label. */
  listNodes(): Promise<NodeView[]>
  /** Saves the node and starts connecting. Resolves with its first view (`connecting`). */
  addRemoteNode(input: AddRemoteNodeInput): Promise<NodeView>
  /** Disconnects and forgets the node. Its sessions leave the sidebar. Nothing on the node changes. */
  removeRemoteNode(input: RemoteNodeReferenceInput): Promise<void>
  /** Connects now (also Retry). Does nothing when the node is connected or connecting. */
  connectRemoteNode(input: RemoteNodeReferenceInput): Promise<void>
  /** Closes the connection and stops automatic retries until the next connect or launch. */
  disconnectRemoteNode(input: RemoteNodeReferenceInput): Promise<void>
  onNodeStatus(listener: (node: NodeView) => void): () => void
  // 113.a.2.8
  listProviderAuthentications(): Promise<ProviderAuthentication[]>
  /** `attemptId` is generated by the renderer before the call, so no update can arrive unrecognised. */
  startProviderSignIn(input: StartProviderSignInInput): Promise<void>
  submitAuthorizationResponse(input: SubmitAuthorizationResponseInput): Promise<void>
  /** Unknown or finished attempts are a no-op. */
  cancelProviderSignIn(input: ProviderSignInReferenceInput): Promise<void>
  /** Main opens the page it holds for this attempt; `authorization_page_unavailable` when it holds none. */
  openAuthorizationPage(input: ProviderSignInReferenceInput): Promise<void>
  /** Main copies the page link to the clipboard; same error as above. */
  copyAuthorizationLink(input: ProviderSignInReferenceInput): Promise<void>
  onProviderSignInUpdate(listener: (update: ProviderSignInUpdate) => void): () => void
  // 114.b.P
  /** The node's slash commands in display order. Defaults to the local node. */
  listSlashCommands(input?: NodeReferenceInput): Promise<SlashCommand[]>
}

/**
 * What the preload exposes as `window.sloDesktop`. Every async method resolves to a plain
 * `BridgeResult` envelope instead of rejecting: `contextBridge` copies a rejected Error without
 * its custom properties, so a thrown `DesktopBridgeError.code` would never reach the renderer.
 * The renderer's `createDesktopBridge` unwraps the envelope and throws `DesktopBridgeError`.
 */
export type SloDesktopPreloadBridge = {
  [TMethod in keyof SloDesktopBridge]: EnvelopedMethod<SloDesktopBridge[TMethod]>
}

type EnvelopedMethod<TMethod> = TMethod extends (...args: infer TArgs) => Promise<infer TValue>
  ? (...args: TArgs) => Promise<BridgeResult<TValue>>
  : TMethod
