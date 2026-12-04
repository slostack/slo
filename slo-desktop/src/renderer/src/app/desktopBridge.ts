import {
  DesktopBridgeError,
  type BridgeResult,
  type SloDesktopBridge,
  type SloDesktopPreloadBridge
} from '../../../shared/contract'

/**
 * Builds the renderer's bridge over the preload's envelope bridge. The preload never rejects
 * (contextBridge would strip the error code), so this is the one place a failure envelope is
 * turned into a `DesktopBridgeError` that renderer code can classify by `code`.
 */
export function createDesktopBridge({ preload }: { preload: SloDesktopPreloadBridge }): SloDesktopBridge {
  return {
    listSessions: () => unwrapBridgeResult({ result: preload.listSessions() }),
    readSessionHistory: (input) => unwrapBridgeResult({ result: preload.readSessionHistory(input) }),
    followSessionHistory: (input) => unwrapBridgeResult({ result: preload.followSessionHistory(input) }),
    reconnect: () => unwrapBridgeResult({ result: preload.reconnect() }),
    onHelperStatus: (listener) => preload.onHelperStatus(listener),
    sendPrompt: (input) => unwrapBridgeResult({ result: preload.sendPrompt(input) }),
    getPromptReceipt: (input) => unwrapBridgeResult({ result: preload.getPromptReceipt(input) }),
    listModels: (input) => unwrapBridgeResult({ result: preload.listModels(input) }),
    getSessionSettings: (input) => unwrapBridgeResult({ result: preload.getSessionSettings(input) }),
    requestSessionSettings: (input) => unwrapBridgeResult({ result: preload.requestSessionSettings(input) }),
    getSettingsReceipt: (input) => unwrapBridgeResult({ result: preload.getSettingsReceipt(input) }),
    hideSession: (input) => unwrapBridgeResult({ result: preload.hideSession(input) }),
    getPreferences: () => unwrapBridgeResult({ result: preload.getPreferences() }),
    savePreferences: (input) => unwrapBridgeResult({ result: preload.savePreferences(input) }),
    listHiddenSessions: () => unwrapBridgeResult({ result: preload.listHiddenSessions() }),
    unhideSession: (input) => unwrapBridgeResult({ result: preload.unhideSession(input) }),
    startSession: () => unwrapBridgeResult({ result: preload.startSession() }),
    resumeSession: (input) => unwrapBridgeResult({ result: preload.resumeSession(input) }),
    stopSession: (input) => unwrapBridgeResult({ result: preload.stopSession(input) }),
    copyText: (input) => unwrapBridgeResult({ result: preload.copyText(input) }),
    listNodes: () => unwrapBridgeResult({ result: preload.listNodes() }),
    addRemoteNode: (input) => unwrapBridgeResult({ result: preload.addRemoteNode(input) }),
    removeRemoteNode: (input) => unwrapBridgeResult({ result: preload.removeRemoteNode(input) }),
    connectRemoteNode: (input) => unwrapBridgeResult({ result: preload.connectRemoteNode(input) }),
    disconnectRemoteNode: (input) => unwrapBridgeResult({ result: preload.disconnectRemoteNode(input) }),
    onHostStopped: (listener) => preload.onHostStopped(listener),
    onNodeStatus: (listener) => preload.onNodeStatus(listener),
    listProviderAuthentications: () => unwrapBridgeResult({ result: preload.listProviderAuthentications() }),
    startProviderSignIn: (input) => unwrapBridgeResult({ result: preload.startProviderSignIn(input) }),
    submitAuthorizationResponse: (input) => unwrapBridgeResult({ result: preload.submitAuthorizationResponse(input) }),
    cancelProviderSignIn: (input) => unwrapBridgeResult({ result: preload.cancelProviderSignIn(input) }),
    openAuthorizationPage: (input) => unwrapBridgeResult({ result: preload.openAuthorizationPage(input) }),
    copyAuthorizationLink: (input) => unwrapBridgeResult({ result: preload.copyAuthorizationLink(input) }),
    onProviderSignInUpdate: (listener) => preload.onProviderSignInUpdate(listener),
    // 114.a.4
    statWorkspacePaths: (input) => unwrapBridgeResult({ result: preload.statWorkspacePaths(input) }),
    listWorkspaceDirectory: (input) => unwrapBridgeResult({ result: preload.listWorkspaceDirectory(input) }),
    listWorkspaceFiles: (input) => unwrapBridgeResult({ result: preload.listWorkspaceFiles(input) }),
    readWorkspaceFile: (input) => unwrapBridgeResult({ result: preload.readWorkspaceFile(input) }),
    // 114.a.5
    writeWorkspaceFile: (input) => unwrapBridgeResult({ result: preload.writeWorkspaceFile(input) }),
    // 114.a.6
    readWorkspaceHeadText: (input) => unwrapBridgeResult({ result: preload.readWorkspaceHeadText(input) }),
    // 114.b.P
    listSlashCommands: (input) => unwrapBridgeResult({ result: preload.listSlashCommands(input) }),
    // 114.b.E
    readWorkspaceGitStatus: (input) => unwrapBridgeResult({ result: preload.readWorkspaceGitStatus(input) }),
    // 114.b.S
    readSloSettings: (input) => unwrapBridgeResult({ result: preload.readSloSettings(input) }),
    saveSloSettings: (input) => unwrapBridgeResult({ result: preload.saveSloSettings(input) }),
    revealSloSetting: (input) => unwrapBridgeResult({ result: preload.revealSloSetting(input) }),
    listUserSkills: (input) => unwrapBridgeResult({ result: preload.listUserSkills(input) }),
    createUserSkill: (input) => unwrapBridgeResult({ result: preload.createUserSkill(input) }),
    statUserSkillPaths: (input) => unwrapBridgeResult({ result: preload.statUserSkillPaths(input) }),
    listUserSkillDirectory: (input) => unwrapBridgeResult({ result: preload.listUserSkillDirectory(input) }),
    listUserSkillFiles: (input) => unwrapBridgeResult({ result: preload.listUserSkillFiles(input) }),
    readUserSkillFile: (input) => unwrapBridgeResult({ result: preload.readUserSkillFile(input) }),
    writeUserSkillFile: (input) => unwrapBridgeResult({ result: preload.writeUserSkillFile(input) }),
    // 114.b.S2
    listSloInstructions: (input) => unwrapBridgeResult({ result: preload.listSloInstructions(input) }),
    statSloInstructionPaths: (input) => unwrapBridgeResult({ result: preload.statSloInstructionPaths(input) }),
    readSloInstructionFile: (input) => unwrapBridgeResult({ result: preload.readSloInstructionFile(input) }),
    writeSloInstructionFile: (input) => unwrapBridgeResult({ result: preload.writeSloInstructionFile(input) })
  }
}

/** Resolves to the envelope's value, or throws `DesktopBridgeError` carrying its stable code. */
export async function unwrapBridgeResult<TValue>({ result }: { result: Promise<BridgeResult<TValue>> }): Promise<TValue> {
  const envelope: BridgeResult<TValue> = await result
  if (envelope.ok) return envelope.value
  throw new DesktopBridgeError(envelope.error)
}
