/**
 * Registers the IPC channels of the settings tab (114.b.S §5.3): the node's saved Slo settings, its user skills and
 * (114.b.S2) its global instruction files.
 * Every handler answers through {@link answerBridgeRequest} (sender check, input schema, BridgeResult envelope) and
 * routes by node exactly like the workspace channels: `splitNodeId` → `helperFor({ nodeId })` → request. Main checks
 * shape only; the helper owns the catalog, the values and the confinement of skill paths.
 *
 * Skill and instruction files are read and saved with the editor's own main-side owners: {@link createWorkspaceFileReader}
 * joins the chunks of `user_skills_read` / `slo_instructions_read`, and {@link createWorkspaceWriteVerifier} sends one
 * write and settles a timed-out save by reading the file back, never by sending it again.
 */
import { ipcMain, type BrowserWindow, type IpcMainInvokeEvent } from 'electron'
import type { z } from 'zod'
import {
  CreateUserSkillInputSchema,
  RevealSloSettingInputSchema,
  SaveSloSettingsInputSchema,
  SettingsIpcChannel,
  SettingsNodeInputSchema,
  StatUserSkillPathsInputSchema,
  UserSkillDirectoryInputSchema,
  UserSkillPathInputSchema,
  WORKSPACE_READ_CHUNK_BYTES,
  WriteUserSkillFileInputSchema,
  // 114.b.S2
  SloInstructionPathInputSchema,
  StatSloInstructionPathsInputSchema,
  WriteSloInstructionFileInputSchema,
  type BridgeResult,
  type NodeId
} from '../../shared/contract'
import type { WorkspaceReadChunk } from '../helper/helperContract'
import { createWorkspaceFileReader, type WorkspaceFileReader } from '../workspace/workspaceFileReader'
import { createWorkspaceWriteVerifier } from '../workspace/workspaceWriteVerifier'
import { answerBridgeRequest, parseBridgeInput } from './bridgeRequest'
import type { WorkspaceHelper } from './registerWorkspaceIpc'
import { splitNodeId } from './splitNodeId'

export interface RegisterSettingsIpcOptions {
  /** The only window whose main frame may call the channels. */
  readonly window: BrowserWindow
  /** The helper of a node, evaluated on every call so a reconnect is visible. Throws like the session channels. */
  readonly helperFor: (input: { readonly nodeId: NodeId }) => WorkspaceHelper
}

type SettingsChannelName = (typeof SettingsIpcChannel)[keyof typeof SettingsIpcChannel]

/**
 * Registers the settings tab's channels for one window.
 *
 * @param {RegisterSettingsIpcOptions} options - The window allowed to call, and the helper of each node.
 * @returns {() => void} Disposer that removes the handlers; call it when the window closes.
 */
export function registerSettingsIpc({ window, helperFor }: RegisterSettingsIpcOptions): () => void {
  const handle = <TSchema extends z.ZodTypeAny, TValue>({
    channel,
    schema,
    action
  }: {
    readonly channel: SettingsChannelName
    readonly schema: TSchema
    readonly action: (input: { readonly nodeId: NodeId; readonly helper: WorkspaceHelper; readonly helperInput: Omit<z.infer<TSchema>, 'nodeId'> }) => Promise<TValue>
  }): void => {
    ipcMain.handle(
      channel,
      (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<TValue>> =>
        answerBridgeRequest({
          event,
          window,
          action: (): Promise<TValue> => {
            const { nodeId, helperInput } = splitNodeId(parseBridgeInput({ schema, payload }) as z.infer<TSchema> & { readonly nodeId?: NodeId })
            return action({ nodeId, helper: helperFor({ nodeId }), helperInput })
          }
        })
    )
  }

  handle({ channel: SettingsIpcChannel.readSloSettings, schema: SettingsNodeInputSchema, action: ({ helper }) => helper.request({ operation: 'slo_settings_read', payload: {} }) })
  handle({
    channel: SettingsIpcChannel.saveSloSettings,
    schema: SaveSloSettingsInputSchema,
    action: ({ helper, helperInput }) => helper.request({ operation: 'slo_settings_write', payload: helperInput })
  })
  handle({
    channel: SettingsIpcChannel.revealSloSetting,
    schema: RevealSloSettingInputSchema,
    action: ({ helper, helperInput }) => helper.request({ operation: 'slo_settings_reveal', payload: helperInput })
  })
  handle({ channel: SettingsIpcChannel.listUserSkills, schema: SettingsNodeInputSchema, action: ({ helper }) => helper.request({ operation: 'user_skills_list', payload: {} }) })
  handle({
    channel: SettingsIpcChannel.createUserSkill,
    schema: CreateUserSkillInputSchema,
    action: ({ helper, helperInput }) => helper.request({ operation: 'user_skill_create', payload: helperInput })
  })
  handle({
    channel: SettingsIpcChannel.statUserSkillPaths,
    schema: StatUserSkillPathsInputSchema,
    action: ({ helper, helperInput }) => helper.request({ operation: 'user_skills_stat', payload: helperInput })
  })
  handle({
    channel: SettingsIpcChannel.listUserSkillDirectory,
    schema: UserSkillDirectoryInputSchema,
    action: ({ helper, helperInput }) => helper.request({ operation: 'user_skills_list_directory', payload: helperInput })
  })
  handle({
    channel: SettingsIpcChannel.listUserSkillFiles,
    schema: SettingsNodeInputSchema,
    action: ({ helper }) => helper.request({ operation: 'user_skills_list_files', payload: {} })
  })
  handle({
    channel: SettingsIpcChannel.readUserSkillFile,
    schema: UserSkillPathInputSchema,
    action: ({ helper, helperInput }) => skillFileReaderOf({ helper }).read({ path: helperInput.path })
  })
  handle({
    channel: SettingsIpcChannel.writeUserSkillFile,
    schema: WriteUserSkillFileInputSchema,
    action: ({ helper, helperInput }) =>
      createWorkspaceWriteVerifier({
        sendWrite: (input) => helper.request({ operation: 'user_skills_write', payload: input }),
        readFile: (input) => skillFileReaderOf({ helper }).read(input)
      }).write(helperInput)
  })
  // 114.b.S2
  handle({
    channel: SettingsIpcChannel.listSloInstructions,
    schema: SettingsNodeInputSchema,
    action: ({ helper }) => helper.request({ operation: 'slo_instructions_list', payload: {} })
  })
  handle({
    channel: SettingsIpcChannel.statSloInstructionPaths,
    schema: StatSloInstructionPathsInputSchema,
    action: ({ helper, helperInput }) => helper.request({ operation: 'slo_instructions_stat', payload: helperInput })
  })
  handle({
    channel: SettingsIpcChannel.readSloInstructionFile,
    schema: SloInstructionPathInputSchema,
    action: ({ helper, helperInput }) => instructionFileReaderOf({ helper }).read({ path: helperInput.path })
  })
  handle({
    channel: SettingsIpcChannel.writeSloInstructionFile,
    schema: WriteSloInstructionFileInputSchema,
    action: ({ helper, helperInput }) =>
      createWorkspaceWriteVerifier({
        sendWrite: (input) => helper.request({ operation: 'slo_instructions_write', payload: input }),
        readFile: (input) => instructionFileReaderOf({ helper }).read(input)
      }).write(helperInput)
  })

  return (): void => {
    Object.values(SettingsIpcChannel).forEach((channel: SettingsChannelName) => {
      ipcMain.removeHandler(channel)
    })
  }
}

/** Reads a whole skill file in chunks; each chunk is its own short helper request with its own 10 s timer. */
function skillFileReaderOf({ helper }: { readonly helper: WorkspaceHelper }): WorkspaceFileReader {
  return createWorkspaceFileReader({
    readChunk: ({ path, offsetBytes }): Promise<WorkspaceReadChunk> =>
      helper.request({ operation: 'user_skills_read', payload: { path, offsetBytes, maxBytes: WORKSPACE_READ_CHUNK_BYTES } })
  })
}

/** Reads a whole instruction file in chunks, like {@link skillFileReaderOf} (114.b.S2). */
function instructionFileReaderOf({ helper }: { readonly helper: WorkspaceHelper }): WorkspaceFileReader {
  return createWorkspaceFileReader({
    readChunk: ({ path, offsetBytes }): Promise<WorkspaceReadChunk> =>
      helper.request({ operation: 'slo_instructions_read', payload: { path, offsetBytes, maxBytes: WORKSPACE_READ_CHUNK_BYTES } })
  })
}
