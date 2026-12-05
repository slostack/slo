/**
 * Preload bridge: exposes `window.sloDesktop` with named methods only (113.a.2.1 §6.6).
 *
 * Every async method resolves to a plain `BridgeResult` envelope and never rejects:
 * `contextBridge` strips custom properties from rejected Errors, so an error code must travel
 * as data. Results from main are parsed with the shared zod schema before they are returned.
 * The renderer's `createDesktopBridge` turns failure envelopes back into `DesktopBridgeError`.
 */
import { contextBridge, ipcRenderer, type IpcRendererEvent } from 'electron'
import { z } from 'zod'
import {
  BridgeFailureSchema,
  DesktopPreferencesSchema,
  FollowStartedSchema,
  FollowUpdateNoticeSchema,
  HelperStatusSchema,
  HistoryPageSchema,
  HostStartResultSchema,
  HostStoppedNoticeSchema,
  IpcChannel,
  LocalSessionSummarySchema,
  ModelOptionSchema,
  NodeViewSchema,
  PromptReceiptSchema,
  ProviderAuthenticationSchema,
  ProviderSignInUpdateSchema,
  SessionSettingsSchema,
  SettingsReceiptSchema,
  SidebarSessionSchema,
  WorkspaceDirectoryListingSchema,
  WorkspaceFileIndexSchema,
  WorkspaceFileSchema,
  FileVersionSchema,
  WorkspaceGitStatusSchema,
  WorkspaceHeadTextSchema,
  WorkspaceStatItemSchema,
  // 114.b.S
  SloSettingsViewSchema,
  UserSkillCreatedSchema,
  UserSkillListSchema,
  // 114.b.S2
  SloInstructionListSchema,
  type BridgeResult,
  type HelperStatus,
  type HostStoppedNotice,
  type IpcChannelName,
  type NodeView,
  type ProviderSignInUpdate,
  type SloDesktopPreloadBridge,
  // 114.b.P
  SlashCommandSchema
} from '../shared/contract'

const MALFORMED_RESPONSE: BridgeResult<never> = {
  ok: false,
  error: { code: 'internal_error', message: 'Slo Desktop received a malformed response from its main process.' }
}

async function invoke<TSchema extends z.ZodTypeAny>(input: {
  channel: IpcChannelName
  payload?: unknown
  resultSchema: TSchema
}): Promise<BridgeResult<z.infer<TSchema>>> {
  let envelope: unknown
  try {
    envelope = await ipcRenderer.invoke(input.channel, input.payload)
  } catch {
    return MALFORMED_RESPONSE
  }
  const failure = BridgeFailureSchema.safeParse(envelope)
  if (failure.success) return { ok: false, error: failure.data.error }
  const success = z.object({ ok: z.literal(true), value: input.resultSchema }).safeParse(envelope)
  return success.success ? { ok: true, value: success.data.value } : MALFORMED_RESPONSE
}

async function invokeForNothing(input: { channel: IpcChannelName; payload?: unknown }): Promise<BridgeResult<void>> {
  const result: BridgeResult<null> = await invoke({ ...input, resultSchema: z.null() })
  return result.ok ? { ok: true, value: undefined } : result
}

function subscribe<TSchema extends z.ZodTypeAny>(input: {
  channel: IpcChannelName
  schema: TSchema
  listener: (payload: z.infer<TSchema>) => void
}): () => void {
  const handler = (_event: IpcRendererEvent, payload: unknown): void => {
    const parsed = input.schema.safeParse(payload)
    if (parsed.success) input.listener(parsed.data)
  }
  ipcRenderer.on(input.channel, handler)
  return () => {
    ipcRenderer.removeListener(input.channel, handler)
  }
}

const bridge: SloDesktopPreloadBridge = {
  listSessions: () => invoke({ channel: IpcChannel.listSessions, resultSchema: z.array(SidebarSessionSchema) }),

  readSessionHistory: (input) =>
    invoke({ channel: IpcChannel.readSessionHistory, payload: input, resultSchema: HistoryPageSchema }),

  followSessionHistory: async ({ onUpdate, ...input }) => {
    const pendingUpdates: z.infer<typeof FollowUpdateNoticeSchema>[] = []
    let subscriptionId: string | null = null
    // Subscribe before asking main to follow, so no update can arrive unobserved.
    const unsubscribe = subscribe({
      channel: IpcChannel.followUpdate,
      schema: FollowUpdateNoticeSchema,
      listener: (notice) => {
        if (subscriptionId === null) pendingUpdates.push(notice)
        else if (notice.subscriptionId === subscriptionId) onUpdate(notice.update)
      }
    })
    const started = await invoke({
      channel: IpcChannel.followSessionHistory,
      payload: input,
      resultSchema: FollowStartedSchema
    })
    if (!started.ok) {
      unsubscribe()
      return started
    }
    subscriptionId = started.value.subscriptionId
    pendingUpdates
      .filter((notice) => notice.subscriptionId === subscriptionId)
      .forEach((notice) => onUpdate(notice.update))
    const stopFollowing = (): void => {
      unsubscribe()
      void ipcRenderer.invoke(IpcChannel.stopFollowing, { subscriptionId })
    }
    return { ok: true, value: stopFollowing }
  },

  reconnect: () => invokeForNothing({ channel: IpcChannel.reconnect }),

  onHelperStatus: (listener: (status: HelperStatus) => void) =>
    subscribe({ channel: IpcChannel.helperStatus, schema: HelperStatusSchema, listener }),

  sendPrompt: (input) => invoke({ channel: IpcChannel.sendPrompt, payload: input, resultSchema: PromptReceiptSchema }),

  getPromptReceipt: (input) =>
    invoke({ channel: IpcChannel.getPromptReceipt, payload: input, resultSchema: PromptReceiptSchema }),

  listModels: (input) =>
    invoke({ channel: IpcChannel.listModels, payload: input, resultSchema: z.array(ModelOptionSchema) }),

  getSessionSettings: (input) =>
    invoke({ channel: IpcChannel.getSessionSettings, payload: input, resultSchema: SessionSettingsSchema }),

  requestSessionSettings: (input) =>
    invoke({ channel: IpcChannel.requestSessionSettings, payload: input, resultSchema: SettingsReceiptSchema }),

  getSettingsReceipt: (input) =>
    invoke({ channel: IpcChannel.getSettingsReceipt, payload: input, resultSchema: SettingsReceiptSchema }),

  hideSession: (input) => invokeForNothing({ channel: IpcChannel.hideSession, payload: input }),

  getPreferences: () => invoke({ channel: IpcChannel.getPreferences, resultSchema: DesktopPreferencesSchema }),

  savePreferences: (input) =>
    invoke({ channel: IpcChannel.savePreferences, payload: input, resultSchema: DesktopPreferencesSchema }),

  listHiddenSessions: () =>
    invoke({ channel: IpcChannel.listHiddenSessions, resultSchema: z.array(LocalSessionSummarySchema) }),

  unhideSession: (input) => invokeForNothing({ channel: IpcChannel.unhideSession, payload: input }),

  startSession: () => invoke({ channel: IpcChannel.startSession, resultSchema: HostStartResultSchema }),

  resumeSession: (input) =>
    invoke({ channel: IpcChannel.resumeSession, payload: input, resultSchema: HostStartResultSchema }),

  stopSession: (input) => invokeForNothing({ channel: IpcChannel.stopSession, payload: input }),

  copyText: (input) => invokeForNothing({ channel: IpcChannel.copyText, payload: input }),

  listNodes: () => invoke({ channel: IpcChannel.listNodes, resultSchema: z.array(NodeViewSchema) }),
  addRemoteNode: (input) => invoke({ channel: IpcChannel.addRemoteNode, payload: input, resultSchema: NodeViewSchema }),
  removeRemoteNode: (input) => invokeForNothing({ channel: IpcChannel.removeRemoteNode, payload: input }),
  connectRemoteNode: (input) => invokeForNothing({ channel: IpcChannel.connectRemoteNode, payload: input }),
  disconnectRemoteNode: (input) => invokeForNothing({ channel: IpcChannel.disconnectRemoteNode, payload: input }),

  onHostStopped: (listener: (notice: HostStoppedNotice) => void) =>
    subscribe({ channel: IpcChannel.hostStopped, schema: HostStoppedNoticeSchema, listener }),

  onNodeStatus: (listener: (node: NodeView) => void) =>
    subscribe({ channel: IpcChannel.nodeStatus, schema: NodeViewSchema, listener }),

  // 113.a.2.8
  listProviderAuthentications: () =>
    invoke({ channel: IpcChannel.listProviderAuthentications, resultSchema: z.array(ProviderAuthenticationSchema) }),

  startProviderSignIn: (input) => invokeForNothing({ channel: IpcChannel.startProviderSignIn, payload: input }),

  submitAuthorizationResponse: (input) =>
    invokeForNothing({ channel: IpcChannel.submitAuthorizationResponse, payload: input }),

  cancelProviderSignIn: (input) => invokeForNothing({ channel: IpcChannel.cancelProviderSignIn, payload: input }),

  openAuthorizationPage: (input) => invokeForNothing({ channel: IpcChannel.openAuthorizationPage, payload: input }),

  copyAuthorizationLink: (input) => invokeForNothing({ channel: IpcChannel.copyAuthorizationLink, payload: input }),

  onProviderSignInUpdate: (listener: (update: ProviderSignInUpdate) => void) =>
    subscribe({ channel: IpcChannel.providerSignInUpdate, schema: ProviderSignInUpdateSchema, listener }),

  // 114.a.4
  statWorkspacePaths: (input) =>
    invoke({ channel: IpcChannel.statWorkspacePaths, payload: input, resultSchema: z.array(WorkspaceStatItemSchema) }),
  listWorkspaceDirectory: (input) =>
    invoke({ channel: IpcChannel.listWorkspaceDirectory, payload: input, resultSchema: WorkspaceDirectoryListingSchema }),
  listWorkspaceFiles: (input) => invoke({ channel: IpcChannel.listWorkspaceFiles, payload: input, resultSchema: WorkspaceFileIndexSchema }),
  readWorkspaceFile: (input) => invoke({ channel: IpcChannel.readWorkspaceFile, payload: input, resultSchema: WorkspaceFileSchema }),
  // 114.a.5
  writeWorkspaceFile: (input) => invoke({ channel: IpcChannel.writeWorkspaceFile, payload: input, resultSchema: FileVersionSchema }),
  // 114.a.6
  readWorkspaceHeadText: (input) =>
    invoke({ channel: IpcChannel.readWorkspaceHeadText, payload: input, resultSchema: WorkspaceHeadTextSchema }),
  // 114.b.P
  listSlashCommands: (input) => invoke({ channel: IpcChannel.listSlashCommands, payload: input, resultSchema: z.array(SlashCommandSchema) }),
  // 114.b.E
  readWorkspaceGitStatus: (input) =>
    invoke({ channel: IpcChannel.readWorkspaceGitStatus, payload: input, resultSchema: WorkspaceGitStatusSchema }),
  // 114.b.S
  readSloSettings: (input) => invoke({ channel: IpcChannel.readSloSettings, payload: input, resultSchema: SloSettingsViewSchema }),
  saveSloSettings: (input) => invoke({ channel: IpcChannel.saveSloSettings, payload: input, resultSchema: SloSettingsViewSchema }),
  revealSloSetting: (input) => invoke({ channel: IpcChannel.revealSloSetting, payload: input, resultSchema: z.string().nullable() }),
  listUserSkills: (input) => invoke({ channel: IpcChannel.listUserSkills, payload: input, resultSchema: UserSkillListSchema }),
  createUserSkill: (input) => invoke({ channel: IpcChannel.createUserSkill, payload: input, resultSchema: UserSkillCreatedSchema }),
  statUserSkillPaths: (input) =>
    invoke({ channel: IpcChannel.statUserSkillPaths, payload: input, resultSchema: z.array(WorkspaceStatItemSchema) }),
  listUserSkillDirectory: (input) =>
    invoke({ channel: IpcChannel.listUserSkillDirectory, payload: input, resultSchema: WorkspaceDirectoryListingSchema }),
  listUserSkillFiles: (input) => invoke({ channel: IpcChannel.listUserSkillFiles, payload: input, resultSchema: WorkspaceFileIndexSchema }),
  readUserSkillFile: (input) => invoke({ channel: IpcChannel.readUserSkillFile, payload: input, resultSchema: WorkspaceFileSchema }),
  writeUserSkillFile: (input) => invoke({ channel: IpcChannel.writeUserSkillFile, payload: input, resultSchema: FileVersionSchema }),
  // 114.b.S2
  listSloInstructions: (input) => invoke({ channel: IpcChannel.listSloInstructions, payload: input, resultSchema: SloInstructionListSchema }),
  statSloInstructionPaths: (input) =>
    invoke({ channel: IpcChannel.statSloInstructionPaths, payload: input, resultSchema: z.array(WorkspaceStatItemSchema) }),
  readSloInstructionFile: (input) => invoke({ channel: IpcChannel.readSloInstructionFile, payload: input, resultSchema: WorkspaceFileSchema }),
  writeSloInstructionFile: (input) => invoke({ channel: IpcChannel.writeSloInstructionFile, payload: input, resultSchema: FileVersionSchema })
}

contextBridge.exposeInMainWorld('sloDesktop', bridge)
