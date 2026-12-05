/**
 * The only module that knows the helper's snake_case wire shape (slo/src/desktop/protocol.py).
 *
 * It encodes camelCase operation inputs into request frames and decodes response and event
 * frames into the camelCase types of `shared/contract.ts`. Nothing outside this file sees
 * snake_case.
 */
import { z } from 'zod'
import {
  AuthenticationStateSchema,
  CommandStatusSchema,
  CredentialKindSchema,
  CredentialSourceSchema,
  DesktopEventKindSchema,
  DesktopErrorSchema,
  HistoryFollowUpdateSchema,
  OwnerKindSchema,
  ProviderIdSchema,
  PromptReceiptStateSchema,
  ReasoningLevelSchema,
  SettingsRequestStateSchema,
  SettingsSourceSchema,
  SessionActivitySchema,
  SessionAvailabilitySchema,
  SessionIdSchema,
  SessionRoleSchema,
  SignInFailureCodeSchema,
  SignInMethodSchema,
  SignInStageSchema,
  type DesktopError,
  type FollowStarted,
  type FollowSessionHistoryInput,
  type FollowUpdateNotice,
  type GetPromptReceiptInput,
  type HistoryEventView,
  type ToolFileChange,
  type HistoryFollowUpdate,
  type HistoryPage,
  type LocalSessionSummary,
  type ModelOption,
  type ProviderAuthentication,
  type ProviderSignInReferenceInput,
  type ProviderSignInUpdate,
  type PromptReceipt,
  type ReadSessionHistoryInput,
  type RequestSessionSettingsInput,
  type SendPromptInput,
  type SessionReferenceInput,
  type SessionRole,
  type SessionSettings,
  type SettingsReceipt,
  type StartProviderSignInInput,
  type SubmitAuthorizationResponseInput,
  type GetSettingsReceiptInput,
  type StopFollowingInput,
  // 114.a.4
  LineEndingSchema,
  ReadOnlyReasonSchema,
  type FileStamp,
  type FileVersion,
  type LineEnding,
  type ReadOnlyReason,
  type WritePrecondition,
  type StatWorkspacePathsInput,
  type WorkspaceDirectoryInput,
  type WorkspaceDirectoryListing,
  type WorkspaceEntry,
  type WorkspaceFileIndex,
  type WorkspaceStatItem,
  // 114.a.6
  HeadTextReasonSchema,
  type HeadTextReason,
  type WorkspacePathInput,
  // 114.b.P
  SlashArgumentModeSchema,
  type SlashCommand,
  // 114.b.E
  WorkingTreeChangeSchema,
  type WorkspaceGitStatus,
  // 114.b.S
  SloSettingKindSchema,
  type CreateUserSkillInput,
  type RevealSloSettingInput,
  type SaveSloSettingsInput,
  type SloSettingsView,
  type StatUserSkillPathsInput,
  type UserSkillCreated,
  type UserSkillDirectoryInput,
  type UserSkillList,
  // 114.b.S2
  SloInstructionListSchema,
  type SloInstructionList,
  type StatSloInstructionPathsInput
} from '../../shared/contract'

/** Version written into every request and checked on every response and event. */
export const HELPER_PROTOCOL_VERSION = 1

/** Length of the short session id; an older helper that omits `short_id` gets the same cut. */
const SHORT_ID_LENGTH = 8

/** Input of operations that take no payload. */
export type EmptyHelperPayload = Record<string, never>

/** Camel-case input and result of every operation the helper answers. */
export interface HelperOperationShapes {
  readonly list_sessions: { readonly payload: EmptyHelperPayload; readonly result: LocalSessionSummary[] }
  readonly read_session_history: { readonly payload: ReadSessionHistoryInput; readonly result: HistoryPage }
  readonly follow_session_history: { readonly payload: FollowSessionHistoryInput; readonly result: FollowStarted }
  readonly stop_following: { readonly payload: StopFollowingInput; readonly result: null }
  readonly send_prompt: { readonly payload: SendPromptInput; readonly result: PromptReceipt }
  readonly get_prompt_receipt: { readonly payload: GetPromptReceiptInput; readonly result: PromptReceipt }
  readonly list_models: { readonly payload: EmptyHelperPayload; readonly result: ModelOption[] }
  readonly get_session_settings: { readonly payload: SessionReferenceInput; readonly result: SessionSettings }
  readonly request_session_settings: { readonly payload: RequestSessionSettingsInput; readonly result: SettingsReceipt }
  readonly get_settings_receipt: { readonly payload: GetSettingsReceiptInput; readonly result: SettingsReceipt }
  readonly list_provider_authentications: { readonly payload: EmptyHelperPayload; readonly result: ProviderAuthentication[] }
  readonly start_provider_sign_in: { readonly payload: StartProviderSignInInput; readonly result: null }
  readonly submit_authorization_response: { readonly payload: SubmitAuthorizationResponseInput; readonly result: null }
  readonly cancel_provider_sign_in: { readonly payload: ProviderSignInReferenceInput; readonly result: null }
  // 114.a.4
  readonly workspace_stat: { readonly payload: StatWorkspacePathsInput; readonly result: WorkspaceStatItem[] }
  readonly workspace_list: { readonly payload: WorkspaceDirectoryInput; readonly result: WorkspaceDirectoryListing }
  readonly workspace_list_files: { readonly payload: SessionReferenceInput; readonly result: WorkspaceFileIndex }
  readonly workspace_read: { readonly payload: WorkspaceReadChunkInput; readonly result: WorkspaceReadChunk }
  // 114.a.5
  readonly workspace_write: { readonly payload: WorkspaceWriteInput; readonly result: WorkspaceWriteResult }
  // 114.a.6
  readonly workspace_head_text: { readonly payload: WorkspacePathInput; readonly result: WorkspaceHeadTextResult }
  // 114.b.P
  readonly list_slash_commands: { readonly payload: EmptyHelperPayload; readonly result: SlashCommand[] }
  // 114.b.E
  readonly workspace_git_status: { readonly payload: SessionReferenceInput; readonly result: WorkspaceGitStatus }
  // 114.b.S
  readonly slo_settings_read: { readonly payload: EmptyHelperPayload; readonly result: SloSettingsView }
  readonly slo_settings_write: { readonly payload: Omit<SaveSloSettingsInput, 'nodeId'>; readonly result: SloSettingsView }
  readonly slo_settings_reveal: { readonly payload: Omit<RevealSloSettingInput, 'nodeId'>; readonly result: string | null }
  readonly user_skills_list: { readonly payload: EmptyHelperPayload; readonly result: UserSkillList }
  readonly user_skill_create: { readonly payload: Omit<CreateUserSkillInput, 'nodeId'>; readonly result: UserSkillCreated }
  readonly user_skills_stat: { readonly payload: Omit<StatUserSkillPathsInput, 'nodeId'>; readonly result: WorkspaceStatItem[] }
  readonly user_skills_list_directory: { readonly payload: Omit<UserSkillDirectoryInput, 'nodeId'>; readonly result: WorkspaceDirectoryListing }
  readonly user_skills_list_files: { readonly payload: EmptyHelperPayload; readonly result: WorkspaceFileIndex }
  readonly user_skills_read: { readonly payload: Omit<WorkspaceReadChunkInput, 'sessionId'>; readonly result: WorkspaceReadChunk }
  readonly user_skills_write: { readonly payload: Omit<WorkspaceWriteInput, 'sessionId'>; readonly result: WorkspaceWriteResult }
  // 114.b.S2
  readonly slo_instructions_list: { readonly payload: EmptyHelperPayload; readonly result: SloInstructionList }
  readonly slo_instructions_stat: { readonly payload: Omit<StatSloInstructionPathsInput, 'nodeId'>; readonly result: WorkspaceStatItem[] }
  readonly slo_instructions_read: { readonly payload: Omit<WorkspaceReadChunkInput, 'sessionId'>; readonly result: WorkspaceReadChunk }
  readonly slo_instructions_write: { readonly payload: Omit<WorkspaceWriteInput, 'sessionId'>; readonly result: WorkspaceWriteResult }
}

/** Wire operation names. */
export type HelperOperation = keyof HelperOperationShapes

export type HelperPayload<TOperation extends HelperOperation> = HelperOperationShapes[TOperation]['payload']

export type HelperResult<TOperation extends HelperOperation> = HelperOperationShapes[TOperation]['result']

/**
 * An event frame, converted to camelCase. `history` is a follow update the renderer receives.
 * `authentication` is a sign-in update: main reads the page URL and never forwards it (113.a.2.8 §2.3).
 */
export type HelperEventFrame =
  | { readonly kind: 'history'; readonly notice: FollowUpdateNotice }
  | {
      readonly kind: 'authentication'
      readonly update: ProviderSignInUpdate
      /** Main only: the page to open or copy. Never forwarded to the renderer. */
      readonly authorizationPageUrl: string | null
    }

/** A response frame after envelope checks. `payload` is still raw and is decoded per operation. */
export type HelperResponse =
  | { readonly kind: 'ok'; readonly requestId: string; readonly payload: unknown }
  | { readonly kind: 'error'; readonly requestId: string; readonly error: DesktopError }

export type HelperFrame =
  | { readonly kind: 'response'; readonly response: HelperResponse }
  | { readonly kind: 'event'; readonly event: HelperEventFrame }

/** A request line as written to the helper's stdin. */
export interface HelperRequestFrame {
  readonly protocol_version: typeof HELPER_PROTOCOL_VERSION
  readonly request_id: string
  readonly operation: HelperOperation
  readonly payload: Record<string, unknown>
}

/** Session fields already reported as unreadable. Each is logged once per process, not once per 5 s list refresh. */
const reportedUnreadableFields: Set<string> = new Set()

/**
 * Builds the `catch` of a tolerant wire field: it returns the fallback and logs the field name the first time.
 * The value is never logged, because it comes from a helper this desktop does not control.
 */
function fallBackAndReportOnce<TFallback>({ field, fallback }: { readonly field: string; readonly fallback: TFallback }): () => TFallback {
  return (): TFallback => {
    if (!reportedUnreadableFields.has(field)) {
      reportedUnreadableFields.add(field)
      console.warn(`[slo-desktop] a session's ${field} could not be read; using ${JSON.stringify(fallback)} for such sessions`)
    }
    return fallback
  }
}

// ── Wire schemas (snake_case, mirroring slo/src/desktop/protocol.py and 113.a.2.1 §4) ──

const WireLocalSessionSummarySchema = z.object({
  session_id: SessionIdSchema,
  label: z.string().min(1),
  // Absent from helpers that predate 113.a.2.7.
  topic_name: z.string().nullable().optional(),
  short_id: z.string().min(1).optional(),
  project_path: z.string(),
  project_name: z.string(),
  updated_at: z.string(),
  availability: SessionAvailabilitySchema,
  activity: SessionActivitySchema,
  /** Optional on the wire; absent means no owner is recorded (113.a.2.4 §5.2). */
  owner_kind: OwnerKindSchema.nullable().optional(),
  // Absent from helpers that predate 113.a.2.12: no parent, and a primary session. A value this desktop cannot
  // read (a parent that is not a UUID, a role it does not know) falls back the same way, so one odd session
  // never fails the whole list of its node. Valid values keep their strict types.
  parent_session_id: SessionIdSchema.nullable()
    .optional()
    .catch(fallBackAndReportOnce({ field: 'parent_session_id', fallback: null })),
  session_role: SessionRoleSchema.optional().catch(fallBackAndReportOnce<SessionRole>({ field: 'session_role', fallback: 'primary' }))
})

// ── Tool file changes (114.a.2) ──

/** The wire shape of `ToolFileChange`. Unknown fields are dropped; `edits`/`content` are present for both operations. */
const WireToolFileChangeSchema = z.discriminatedUnion('operation', [
  z.object({
    operation: z.literal('edit'),
    path: z.string().min(1),
    edits: z.array(z.object({ old_text: z.string(), new_text: z.string() })).min(1)
  }),
  z.object({ operation: z.literal('write'), path: z.string().min(1), content: z.string() })
])

function toToolFileChange(wire: z.infer<typeof WireToolFileChangeSchema>): ToolFileChange {
  if (wire.operation === 'write') return { operation: 'write', path: wire.path, content: wire.content }
  return {
    operation: 'edit',
    path: wire.path,
    edits: wire.edits.map((pair: { readonly old_text: string; readonly new_text: string }) => ({ oldText: pair.old_text, newText: pair.new_text }))
  }
}

const WireHistoryEventSchema = z.object({
  event_id: z.string(),
  sequence: z.number().int().min(1),
  turn_id: z.string().nullable(),
  iteration: z.number().int().min(0),
  kind: DesktopEventKindSchema,
  recorded_at: z.string(),
  text: z.string().nullable(),
  delta_kind: z.string().nullable(),
  block_id: z.string().nullable(),
  tool_name: z.string().nullable(),
  tool_call_id: z.string().nullable(),
  tool_input_preview: z.string().nullable(),
  tool_output: z.string().nullable(),
  error_message: z.string().nullable(),
  channel_message_id: z.string().nullable(),
  // Absent from helpers that predate 113.a.2.6.
  result_text: z.string().nullable().optional(),
  command_status: CommandStatusSchema.nullable().optional(),
  restore_draft: z.string().nullable().optional(),
  // 113.a.2.7: absent from helpers that predate it.
  previous_model_name: z.string().nullable().optional(),
  previous_reasoning_level: z.string().nullable().optional(),
  model_name: z.string().nullable().optional(),
  reasoning_level: z.string().nullable().optional(),
  // 114.a.2: absent from older helpers. A shape this desktop does not know (a newer helper) becomes null, so one
  // change never fails the whole page (D16).
  tool_file_change: WireToolFileChangeSchema.nullable().optional().catch(null)
})

const WireHistoryPageSchema = z.object({
  session_id: SessionIdSchema,
  events: z.array(WireHistoryEventSchema),
  last_sequence: z.number().int().min(0),
  revision: z.string(),
  earlier_omitted: z.boolean()
})

const WireHistoryFollowUpdateSchema = z.object({
  kind: HistoryFollowUpdateSchema.shape.kind,
  page: WireHistoryPageSchema.nullable(),
  error: DesktopErrorSchema.nullable()
})

const WirePromptReceiptSchema = z.object({
  client_message_id: z.string().uuid(),
  session_id: SessionIdSchema,
  state: PromptReceiptStateSchema,
  message_index: z.number().int().min(1),
  cancel_reason: z.string().nullable()
})

const WireModelOptionSchema = z.object({
  model_name: z.string().min(1),
  display_name: z.string().min(1),
  provider: z.string().min(1),
  reasoning_levels: z.array(ReasoningLevelSchema),
  default_reasoning_level: ReasoningLevelSchema
})

const WireModelListSchema = z.object({ models: z.array(WireModelOptionSchema) })

// 114.b.P: one command of slo/src/desktop/commands/dao.py SlashCommandViewDAO.
const WireSlashCommandSchema = z.object({
  name: z.string().min(1),
  description: z.string(),
  aliases: z.array(z.string()),
  argument_mode: SlashArgumentModeSchema,
  usage: z.string().nullable(),
  argument_hint: z.string().nullable(),
  argument_choices: z.array(z.string())
})

const WireSlashCommandListSchema = z.object({ commands: z.array(WireSlashCommandSchema) })

const WireSessionSettingsSchema = z.object({
  model_name: z.string().nullable(),
  reasoning_level: ReasoningLevelSchema.nullable(),
  source: SettingsSourceSchema,
  can_change: z.boolean()
})

const WireSettingsReceiptSchema = z.object({
  client_request_id: z.string().uuid(),
  session_id: SessionIdSchema,
  state: SettingsRequestStateSchema,
  outcome_message: z.string().nullable()
})

const WireFollowStartedSchema = z.object({ subscription_id: z.string().uuid() })

const WireSessionListSchema = z.object({ sessions: z.array(WireLocalSessionSummarySchema) })

/** An operation with no result body. Any object is accepted; its fields are not used. */
const WireEmptyResultSchema = z.object({})

const WireResponseFrameSchema = z.discriminatedUnion('outcome', [
  z.object({
    protocol_version: z.literal(HELPER_PROTOCOL_VERSION),
    request_id: z.string().uuid(),
    outcome: z.literal('ok'),
    payload: z.unknown()
  }),
  z.object({
    protocol_version: z.literal(HELPER_PROTOCOL_VERSION),
    request_id: z.string().uuid(),
    outcome: z.literal('error'),
    error: DesktopErrorSchema
  })
])

const WireEventFrameSchema = z
  .object({
    protocol_version: z.literal(HELPER_PROTOCOL_VERSION),
    subscription_id: z.string().uuid(),
    event: HistoryFollowUpdateSchema.shape.kind,
    payload: WireHistoryFollowUpdateSchema
  })
  .refine((frame) => frame.event === frame.payload.kind, {
    message: 'event name must match the payload kind'
  })

// ── Provider authentication wire (113.a.2.8 §9.2, §9.6) ──

const WireProviderAuthenticationSchema = z.object({
  provider: ProviderIdSchema,
  display_name: z.string().min(1),
  methods: z.array(SignInMethodSchema).min(1),
  state: AuthenticationStateSchema,
  source: CredentialSourceSchema.nullable(),
  auth_type: CredentialKindSchema.nullable(),
  subject: z.string().nullable(),
  expires_at: z.string().nullable(),
  notice: z.string().nullable()
})

const WireProviderListSchema = z.object({ providers: z.array(WireProviderAuthenticationSchema) })

/** Nullable fields may be absent from an update; an absent field converts to null. */
const WireSignInUpdateSchema = z.object({
  attempt_id: z.string().uuid(),
  provider: ProviderIdSchema,
  method: SignInMethodSchema,
  stage: SignInStageSchema,
  authorization_page_url: z.string().nullable().optional(),
  redirect_uri: z.string().nullable().optional(),
  user_code: z.string().nullable().optional(),
  verification_uri: z.string().nullable().optional(),
  expires_in_seconds: z.number().int().positive().nullable().optional(),
  subject: z.string().nullable().optional(),
  message: z.string().nullable().optional(),
  failure_code: SignInFailureCodeSchema.nullable().optional()
})

const WireAuthenticationEventFrameSchema = z
  .object({
    protocol_version: z.literal(HELPER_PROTOCOL_VERSION),
    subscription_id: z.string().uuid(),
    event: z.literal('authentication_update'),
    payload: WireSignInUpdateSchema
  })
  .refine((frame) => frame.subscription_id === frame.payload.attempt_id, {
    message: 'subscription_id must equal payload.attempt_id'
  })

type WireHistoryEvent = z.infer<typeof WireHistoryEventSchema>
type WireHistoryPage = z.infer<typeof WireHistoryPageSchema>
type WireHistoryFollowUpdate = z.infer<typeof WireHistoryFollowUpdateSchema>
type WireLocalSessionSummary = z.infer<typeof WireLocalSessionSummarySchema>
type WirePromptReceipt = z.infer<typeof WirePromptReceiptSchema>
type WireModelOption = z.infer<typeof WireModelOptionSchema>
type WireSessionSettings = z.infer<typeof WireSessionSettingsSchema>
type WireSettingsReceipt = z.infer<typeof WireSettingsReceiptSchema>
type WireProviderAuthentication = z.infer<typeof WireProviderAuthenticationSchema>
type WireSignInUpdate = z.infer<typeof WireSignInUpdateSchema>

// ── Workspace (114) ───────────────────────────────────────────────────────────
// Wire shapes of slo/src/desktop/workspace/dao.py (114.a.4 §6.3.4). 114.a.5 and 114.a.6 add theirs here.

/** One chunk request. Main asks again from `offsetBytes + chunk length` until a chunk says `isLast`. */
export interface WorkspaceReadChunkInput {
  readonly sessionId: string
  readonly path: string
  readonly offsetBytes: number
  readonly maxBytes: number
}

/** One chunk of a file, as main assembles it. It never reaches the renderer. */
export interface WorkspaceReadChunk {
  readonly path: string
  readonly version: FileVersion
  readonly totalBytes: number
  readonly offsetBytes: number
  readonly chunkBase64: string
  readonly isLast: boolean
  readonly isBinary: boolean
  readonly readOnlyReason: ReadOnlyReason | null
  readonly lineEnding: LineEnding
}

const WireFileStampSchema = z.object({ mtime_ns: z.string().regex(/^\d+$/), size_bytes: z.number().int().min(0) })
const WireFileVersionSchema = WireFileStampSchema.extend({ sha256: z.string().regex(/^[0-9a-f]{64}$/) })
const WireWorkspaceEntrySchema = z.object({
  name: z.string().min(1),
  path: z.string(),
  kind: z.enum(['file', 'directory']),
  size_bytes: z.number().int().min(0).nullable(),
  is_symlink: z.boolean()
})
const WireWorkspaceStatSchema = z.object({
  items: z.array(
    z.object({
      path: z.string(),
      outcome: z.enum(['ok', 'error']),
      entry: WireWorkspaceEntrySchema.nullish(),
      stamp: WireFileStampSchema.nullish(),
      error: DesktopErrorSchema.nullish()
    })
  )
})
const WireWorkspaceListingSchema = z.object({
  directory: z.string(),
  entries: z.array(WireWorkspaceEntrySchema),
  truncated: z.boolean()
})
const WireWorkspaceIndexSchema = z.object({ paths: z.array(z.string()), truncated: z.boolean() })
const WireWorkspaceReadSchema = z.object({
  path: z.string(),
  version: WireFileVersionSchema,
  total_bytes: z.number().int().min(0),
  offset_bytes: z.number().int().min(0),
  chunk_base64: z.string(),
  is_last: z.boolean(),
  is_binary: z.boolean(),
  read_only_reason: ReadOnlyReasonSchema.nullable(),
  line_ending: LineEndingSchema
})

// 114.a.5
/** One write request: the whole content, base64, and the precondition it must meet on the helper. */
export interface WorkspaceWriteInput {
  readonly sessionId: string
  readonly path: string
  readonly contentBase64: string
  readonly precondition: WritePrecondition
  readonly expectedVersion?: FileVersion
}

/** The file after a write: its normalised path and new version. */
export interface WorkspaceWriteResult {
  readonly path: string
  readonly version: FileVersion
}

const WireWorkspaceWriteSchema = z.object({ path: z.string(), version: WireFileVersionSchema })

// 114.a.6
/** The HEAD version as the helper sends it; main decodes the bytes before the renderer sees them. */
export interface WorkspaceHeadTextResult {
  readonly path: string
  readonly existsInHead: boolean
  readonly contentBase64: string | null
  readonly isBinary: boolean
  readonly reason: HeadTextReason | null
}

const WireWorkspaceHeadTextSchema = z.object({
  path: z.string(),
  exists_in_head: z.boolean(),
  content_base64: z.string().nullable(),
  is_binary: z.boolean(),
  reason: HeadTextReasonSchema.nullable()
})

// 114.b.E
const WireWorkspaceGitStatusSchema = z.object({
  is_repository: z.boolean(),
  branch: z.string().nullable(),
  changes: z.array(z.object({ path: z.string(), change: WorkingTreeChangeSchema })),
  truncated: z.boolean()
})

// 114.b.S
// Wire shapes of slo/src/desktop/slo_settings/dao.py and slo/src/desktop/user_skills/dao.py.
const WireSloSettingSchema = z.object({
  name: z.string(),
  label: z.string(),
  group: z.string(),
  description: z.string(),
  kind: SloSettingKindSchema,
  choices: z.array(z.string()),
  default_hint: z.string(),
  is_secret: z.boolean(),
  saved_value: z.string().nullable(),
  has_saved_value: z.boolean(),
  environment_value: z.string().nullable(),
  is_set_by_environment: z.boolean()
})
const WireSloSettingsViewSchema = z.object({
  settings_file: z.string(),
  revision: z.string().nullable(),
  settings: z.array(WireSloSettingSchema)
})
const WireSloSettingRevealedSchema = z.object({ name: z.string(), value: z.string().nullable() })
const WireUserSkillListSchema = z.object({
  folder: z.string(),
  skills: z.array(z.object({ slug: z.string(), path: z.string(), name: z.string(), description: z.string() })),
  truncated: z.boolean()
})

function toSloSettingsView(wire: z.infer<typeof WireSloSettingsViewSchema>): SloSettingsView {
  return {
    settingsFile: wire.settings_file,
    revision: wire.revision,
    settings: wire.settings.map((setting) => ({
      name: setting.name,
      label: setting.label,
      group: setting.group,
      description: setting.description,
      kind: setting.kind,
      choices: setting.choices,
      defaultHint: setting.default_hint,
      isSecret: setting.is_secret,
      savedValue: setting.saved_value,
      hasSavedValue: setting.has_saved_value,
      environmentValue: setting.environment_value,
      isSetByEnvironment: setting.is_set_by_environment
    }))
  }
}

/** The write payload of `workspace_write` and `user_skills_write`, without the session. */
function encodeWritePayload({ path, contentBase64, precondition, expectedVersion }: Omit<WorkspaceWriteInput, 'sessionId'>): Record<string, unknown> {
  return {
    path,
    content_base64: contentBase64,
    precondition,
    ...(expectedVersion === undefined
      ? {}
      : { expected_version: { mtime_ns: expectedVersion.mtimeNs, size_bytes: expectedVersion.sizeBytes, sha256: expectedVersion.sha256 } })
  }
}

function decodeWriteResult(payload: unknown): WorkspaceWriteResult {
  const wire = WireWorkspaceWriteSchema.parse(payload)
  return { path: wire.path, version: toFileVersion(wire.version) }
}

function toFileStamp(wire: z.infer<typeof WireFileStampSchema>): FileStamp {
  return { mtimeNs: wire.mtime_ns, sizeBytes: wire.size_bytes }
}

function toFileVersion(wire: z.infer<typeof WireFileVersionSchema>): FileVersion {
  return { ...toFileStamp(wire), sha256: wire.sha256 }
}

function toWorkspaceEntry(wire: z.infer<typeof WireWorkspaceEntrySchema>): WorkspaceEntry {
  return { name: wire.name, path: wire.path, kind: wire.kind, sizeBytes: wire.size_bytes, isSymlink: wire.is_symlink }
}

function toWorkspaceStatItems(wire: z.infer<typeof WireWorkspaceStatSchema>): WorkspaceStatItem[] {
  return wire.items.map(
    (item): WorkspaceStatItem => ({
      path: item.path,
      outcome: item.outcome,
      entry: item.entry == null ? null : toWorkspaceEntry(item.entry),
      stamp: item.stamp == null ? null : toFileStamp(item.stamp),
      error: item.error ?? null
    })
  )
}

function toWorkspaceReadChunk(wire: z.infer<typeof WireWorkspaceReadSchema>): WorkspaceReadChunk {
  return {
    path: wire.path,
    version: toFileVersion(wire.version),
    totalBytes: wire.total_bytes,
    offsetBytes: wire.offset_bytes,
    chunkBase64: wire.chunk_base64,
    isLast: wire.is_last,
    isBinary: wire.is_binary,
    readOnlyReason: wire.read_only_reason,
    lineEnding: wire.line_ending
  }
}

// ── Per-operation codecs ──────────────────────────────────────────────────────

/** Decodes the empty success body of an operation whose result is `null` (start, submit, cancel, stop). */
function decodeEmptyResult(payload: unknown): null {
  WireEmptyResultSchema.parse(payload)
  return null
}

interface HelperCodec<TOperation extends HelperOperation> {
  /** Builds the snake_case payload with explicit keys, because the helper's models forbid extra keys. */
  readonly encodePayload: (payload: HelperPayload<TOperation>) => Record<string, unknown>
  /** Parses and converts a success payload. Throws a ZodError when the payload breaks the contract. */
  readonly decodeResult: (payload: unknown) => HelperResult<TOperation>
}

const helperCodecs: { readonly [TOperation in HelperOperation]: HelperCodec<TOperation> } = {
  list_sessions: {
    encodePayload: () => ({}),
    decodeResult: (payload) => WireSessionListSchema.parse(payload).sessions.map(toLocalSessionSummary)
  },
  read_session_history: {
    encodePayload: ({ sessionId, afterSequence }) => ({ session_id: sessionId, after_sequence: afterSequence }),
    decodeResult: (payload) => toHistoryPage(WireHistoryPageSchema.parse(payload))
  },
  follow_session_history: {
    encodePayload: ({ sessionId, afterSequence, revision }) => ({
      session_id: sessionId,
      after_sequence: afterSequence,
      revision: revision ?? null
    }),
    decodeResult: (payload) => toFollowStarted(WireFollowStartedSchema.parse(payload))
  },
  stop_following: {
    encodePayload: ({ subscriptionId }) => ({ subscription_id: subscriptionId }),
    decodeResult: decodeEmptyResult
  },
  send_prompt: {
    encodePayload: ({ sessionId, clientMessageId, text }) => ({
      session_id: sessionId,
      client_message_id: clientMessageId,
      text
    }),
    decodeResult: (payload) => toPromptReceipt(WirePromptReceiptSchema.parse(payload))
  },
  get_prompt_receipt: {
    encodePayload: ({ clientMessageId }) => ({ client_message_id: clientMessageId }),
    decodeResult: (payload) => toPromptReceipt(WirePromptReceiptSchema.parse(payload))
  },
  list_models: {
    encodePayload: () => ({}),
    decodeResult: (payload) => WireModelListSchema.parse(payload).models.map(toModelOption)
  },
  get_session_settings: {
    encodePayload: ({ sessionId }) => ({ session_id: sessionId }),
    decodeResult: (payload) => toSessionSettings(WireSessionSettingsSchema.parse(payload))
  },
  request_session_settings: {
    // Unset keys are omitted, not null: the helper's model treats an absent key as "leave unchanged".
    encodePayload: ({ sessionId, clientRequestId, modelName, reasoningLevel }) => ({
      session_id: sessionId,
      client_request_id: clientRequestId,
      ...(modelName === undefined ? {} : { model_name: modelName }),
      ...(reasoningLevel === undefined ? {} : { reasoning_level: reasoningLevel })
    }),
    decodeResult: (payload) => toSettingsReceipt(WireSettingsReceiptSchema.parse(payload))
  },
  get_settings_receipt: {
    encodePayload: ({ clientRequestId }) => ({ client_request_id: clientRequestId }),
    decodeResult: (payload) => toSettingsReceipt(WireSettingsReceiptSchema.parse(payload))
  },
  list_provider_authentications: {
    encodePayload: () => ({}),
    decodeResult: (payload) => WireProviderListSchema.parse(payload).providers.map(toProviderAuthentication)
  },
  start_provider_sign_in: {
    // Only the api_key method carries a key. An OAuth start has no api_key field at all (113.a.2.8 §9.6).
    encodePayload: (payload) => ({
      attempt_id: payload.attemptId,
      provider: payload.provider,
      method: payload.method,
      ...(payload.method === 'api_key' ? { api_key: payload.apiKey } : {})
    }),
    decodeResult: decodeEmptyResult
  },
  submit_authorization_response: {
    encodePayload: ({ attemptId, authorizationResponse }) => ({
      attempt_id: attemptId,
      authorization_response: authorizationResponse
    }),
    decodeResult: decodeEmptyResult
  },
  cancel_provider_sign_in: {
    encodePayload: ({ attemptId }) => ({ attempt_id: attemptId }),
    decodeResult: decodeEmptyResult
  },
  // 114.a.4
  workspace_stat: {
    encodePayload: ({ sessionId, paths }) => ({ session_id: sessionId, paths }),
    decodeResult: (payload) => toWorkspaceStatItems(WireWorkspaceStatSchema.parse(payload))
  },
  workspace_list: {
    encodePayload: ({ sessionId, directory }) => ({ session_id: sessionId, directory }),
    decodeResult: (payload) => {
      const wire = WireWorkspaceListingSchema.parse(payload)
      return { directory: wire.directory, entries: wire.entries.map(toWorkspaceEntry), truncated: wire.truncated }
    }
  },
  workspace_list_files: {
    encodePayload: ({ sessionId }) => ({ session_id: sessionId }),
    decodeResult: (payload) => WireWorkspaceIndexSchema.parse(payload)
  },
  workspace_read: {
    encodePayload: ({ sessionId, path, offsetBytes, maxBytes }) => ({
      session_id: sessionId,
      path,
      offset_bytes: offsetBytes,
      max_bytes: maxBytes
    }),
    decodeResult: (payload) => toWorkspaceReadChunk(WireWorkspaceReadSchema.parse(payload))
  },
  // 114.a.5
  workspace_write: {
    encodePayload: ({ sessionId, ...write }) => ({ session_id: sessionId, ...encodeWritePayload(write) }),
    decodeResult: decodeWriteResult
  },
  // 114.a.6
  workspace_head_text: {
    encodePayload: ({ sessionId, path }) => ({ session_id: sessionId, path }),
    decodeResult: (payload) => {
      const wire = WireWorkspaceHeadTextSchema.parse(payload)
      return { path: wire.path, existsInHead: wire.exists_in_head, contentBase64: wire.content_base64, isBinary: wire.is_binary, reason: wire.reason }
    }
  },
  // 114.b.P
  list_slash_commands: {
    encodePayload: () => ({}),
    decodeResult: (payload) => WireSlashCommandListSchema.parse(payload).commands.map(toSlashCommand)
  },
  // 114.b.E
  workspace_git_status: {
    encodePayload: ({ sessionId }) => ({ session_id: sessionId }),
    decodeResult: (payload) => {
      const wire = WireWorkspaceGitStatusSchema.parse(payload)
      return { isRepository: wire.is_repository, branch: wire.branch, changes: wire.changes, truncated: wire.truncated }
    }
  },
  // 114.b.S
  slo_settings_read: {
    encodePayload: () => ({}),
    decodeResult: (payload) => toSloSettingsView(WireSloSettingsViewSchema.parse(payload))
  },
  slo_settings_write: {
    encodePayload: ({ revision, changes }) => ({ revision, changes: changes.map(({ name, value }) => ({ name, value })) }),
    decodeResult: (payload) => toSloSettingsView(WireSloSettingsViewSchema.parse(payload))
  },
  slo_settings_reveal: {
    encodePayload: ({ name }) => ({ name }),
    decodeResult: (payload) => WireSloSettingRevealedSchema.parse(payload).value
  },
  user_skills_list: {
    encodePayload: () => ({}),
    decodeResult: (payload) => WireUserSkillListSchema.parse(payload)
  },
  user_skill_create: {
    encodePayload: ({ slug, description }) => ({ slug, description }),
    decodeResult: decodeWriteResult
  },
  user_skills_stat: {
    encodePayload: ({ paths }) => ({ paths }),
    decodeResult: (payload) => toWorkspaceStatItems(WireWorkspaceStatSchema.parse(payload))
  },
  user_skills_list_directory: {
    encodePayload: ({ directory }) => ({ directory }),
    decodeResult: (payload) => {
      const wire = WireWorkspaceListingSchema.parse(payload)
      return { directory: wire.directory, entries: wire.entries.map(toWorkspaceEntry), truncated: wire.truncated }
    }
  },
  user_skills_list_files: {
    encodePayload: () => ({}),
    decodeResult: (payload) => WireWorkspaceIndexSchema.parse(payload)
  },
  user_skills_read: {
    encodePayload: ({ path, offsetBytes, maxBytes }) => ({ path, offset_bytes: offsetBytes, max_bytes: maxBytes }),
    decodeResult: (payload) => toWorkspaceReadChunk(WireWorkspaceReadSchema.parse(payload))
  },
  user_skills_write: {
    encodePayload: encodeWritePayload,
    decodeResult: decodeWriteResult
  },
  // 114.b.S2. The list's keys are single words, the same in snake_case and camelCase, so the contract schema reads the wire.
  slo_instructions_list: {
    encodePayload: () => ({}),
    decodeResult: (payload) => SloInstructionListSchema.parse(payload)
  },
  slo_instructions_stat: {
    encodePayload: ({ paths }) => ({ paths }),
    decodeResult: (payload) => toWorkspaceStatItems(WireWorkspaceStatSchema.parse(payload))
  },
  slo_instructions_read: {
    encodePayload: ({ path, offsetBytes, maxBytes }) => ({ path, offset_bytes: offsetBytes, max_bytes: maxBytes }),
    decodeResult: (payload) => toWorkspaceReadChunk(WireWorkspaceReadSchema.parse(payload))
  },
  slo_instructions_write: {
    encodePayload: encodeWritePayload,
    decodeResult: decodeWriteResult
  }
}

/** Builds one request line. `requestId` must be a fresh UUID per request. */
export function encodeHelperRequest<TOperation extends HelperOperation>(input: {
  readonly requestId: string
  readonly operation: TOperation
  readonly payload: HelperPayload<TOperation>
}): HelperRequestFrame {
  return {
    protocol_version: HELPER_PROTOCOL_VERSION,
    request_id: input.requestId,
    operation: input.operation,
    payload: helperCodecs[input.operation].encodePayload(input.payload)
  }
}

/** Converts a success payload into the camelCase result. Throws a ZodError when it does not match. */
export function decodeHelperResult<TOperation extends HelperOperation>(input: {
  readonly operation: TOperation
  readonly payload: unknown
}): HelperResult<TOperation> {
  return helperCodecs[input.operation].decodeResult(input.payload)
}

/**
 * Classifies one parsed stdout line as a response or an event.
 *
 * Returns null when the line matches neither shape. Callers drop it, because a line that breaks
 * the contract cannot be answered safely.
 */
export function parseHelperFrame(value: unknown): HelperFrame | null {
  const response = WireResponseFrameSchema.safeParse(value)
  if (response.success) return { kind: 'response', response: toHelperResponse(response.data) }
  const historyEvent = WireEventFrameSchema.safeParse(value)
  if (historyEvent.success) return { kind: 'event', event: toHistoryEventFrame(historyEvent.data) }
  const authenticationEvent = WireAuthenticationEventFrameSchema.safeParse(value)
  if (authenticationEvent.success) return { kind: 'event', event: toAuthenticationEventFrame(authenticationEvent.data) }
  return null
}

// ── Conversions (snake_case wire → camelCase contract) ────────────────────────

function toHelperResponse(wire: z.infer<typeof WireResponseFrameSchema>): HelperResponse {
  switch (wire.outcome) {
    case 'ok':
      return { kind: 'ok', requestId: wire.request_id, payload: wire.payload }
    case 'error':
      return { kind: 'error', requestId: wire.request_id, error: wire.error }
  }
}

function toHistoryEventFrame(wire: z.infer<typeof WireEventFrameSchema>): HelperEventFrame {
  return {
    kind: 'history',
    notice: { subscriptionId: wire.subscription_id, update: toHistoryFollowUpdate(wire.payload) }
  }
}

/** The page URL leaves this module only as `authorizationPageUrl`; the update type has no field for it. */
function toAuthenticationEventFrame(wire: z.infer<typeof WireAuthenticationEventFrameSchema>): HelperEventFrame {
  const authorizationPageUrl: string | null = wire.payload.authorization_page_url ?? null
  return {
    kind: 'authentication',
    update: toProviderSignInUpdate({ wire: wire.payload, hasAuthorizationPage: authorizationPageUrl !== null }),
    authorizationPageUrl
  }
}

function toProviderSignInUpdate({
  wire,
  hasAuthorizationPage
}: {
  readonly wire: WireSignInUpdate
  readonly hasAuthorizationPage: boolean
}): ProviderSignInUpdate {
  return {
    attemptId: wire.attempt_id,
    provider: wire.provider,
    method: wire.method,
    stage: wire.stage,
    hasAuthorizationPage,
    redirectUri: wire.redirect_uri ?? null,
    userCode: wire.user_code ?? null,
    verificationUri: wire.verification_uri ?? null,
    expiresInSeconds: wire.expires_in_seconds ?? null,
    subject: wire.subject ?? null,
    message: wire.message ?? null,
    failureCode: wire.failure_code ?? null
  }
}

function toProviderAuthentication(wire: WireProviderAuthentication): ProviderAuthentication {
  return {
    provider: wire.provider,
    displayName: wire.display_name,
    methods: wire.methods,
    state: wire.state,
    source: wire.source,
    authType: wire.auth_type,
    subject: wire.subject,
    expiresAt: wire.expires_at,
    notice: wire.notice
  }
}

function toLocalSessionSummary(wire: WireLocalSessionSummary): LocalSessionSummary {
  return {
    sessionId: wire.session_id,
    label: wire.label,
    topicName: wire.topic_name ?? null,
    shortId: wire.short_id ?? wire.session_id.slice(0, SHORT_ID_LENGTH),
    projectPath: wire.project_path,
    projectName: wire.project_name,
    updatedAt: wire.updated_at,
    availability: wire.availability,
    activity: wire.activity,
    ownerKind: wire.owner_kind ?? null,
    parentSessionId: wire.parent_session_id ?? null,
    sessionRole: wire.session_role ?? 'primary'
  }
}

function toHistoryEventView(wire: WireHistoryEvent): HistoryEventView {
  return {
    eventId: wire.event_id,
    sequence: wire.sequence,
    turnId: wire.turn_id,
    iteration: wire.iteration,
    kind: wire.kind,
    recordedAt: wire.recorded_at,
    text: wire.text,
    deltaKind: wire.delta_kind,
    blockId: wire.block_id,
    toolName: wire.tool_name,
    toolCallId: wire.tool_call_id,
    toolInputPreview: wire.tool_input_preview,
    toolOutput: wire.tool_output,
    errorMessage: wire.error_message,
    channelMessageId: wire.channel_message_id,
    resultText: wire.result_text ?? null,
    commandStatus: wire.command_status ?? null,
    restoreDraft: wire.restore_draft ?? null,
    previousModelName: wire.previous_model_name ?? null,
    previousReasoningLevel: wire.previous_reasoning_level ?? null,
    modelName: wire.model_name ?? null,
    reasoningLevel: wire.reasoning_level ?? null,
    toolFileChange: wire.tool_file_change == null ? null : toToolFileChange(wire.tool_file_change)
  }
}

function toHistoryPage(wire: WireHistoryPage): HistoryPage {
  return {
    sessionId: wire.session_id,
    events: wire.events.map(toHistoryEventView),
    lastSequence: wire.last_sequence,
    revision: wire.revision,
    earlierOmitted: wire.earlier_omitted
  }
}

function toHistoryFollowUpdate(wire: WireHistoryFollowUpdate): HistoryFollowUpdate {
  return {
    kind: wire.kind,
    page: wire.page === null ? null : toHistoryPage(wire.page),
    error: wire.error
  }
}

function toPromptReceipt(wire: WirePromptReceipt): PromptReceipt {
  return {
    clientMessageId: wire.client_message_id,
    sessionId: wire.session_id,
    state: wire.state,
    messageIndex: wire.message_index,
    cancelReason: wire.cancel_reason
  }
}

function toFollowStarted(wire: z.infer<typeof WireFollowStartedSchema>): FollowStarted {
  return { subscriptionId: wire.subscription_id }
}

function toModelOption(wire: WireModelOption): ModelOption {
  return {
    modelName: wire.model_name,
    displayName: wire.display_name,
    provider: wire.provider,
    reasoningLevels: wire.reasoning_levels,
    defaultReasoningLevel: wire.default_reasoning_level
  }
}

function toSlashCommand(wire: z.infer<typeof WireSlashCommandSchema>): SlashCommand {
  return {
    name: wire.name,
    description: wire.description,
    aliases: wire.aliases,
    argumentMode: wire.argument_mode,
    usage: wire.usage,
    argumentHint: wire.argument_hint,
    argumentChoices: wire.argument_choices
  }
}

function toSessionSettings(wire: WireSessionSettings): SessionSettings {
  return {
    modelName: wire.model_name,
    reasoningLevel: wire.reasoning_level,
    source: wire.source,
    canChange: wire.can_change
  }
}

function toSettingsReceipt(wire: WireSettingsReceipt): SettingsReceipt {
  return {
    clientRequestId: wire.client_request_id,
    sessionId: wire.session_id,
    state: wire.state,
    outcomeMessage: wire.outcome_message
  }
}
