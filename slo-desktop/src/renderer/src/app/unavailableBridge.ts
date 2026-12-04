import { DesktopBridgeError, type SloDesktopBridge } from '../../../shared/contract'

const UNAVAILABLE_MESSAGE: string =
  'Slo bridge is not available in this preview. Run npm run dev to connect to the helper.'

function rejectUnavailable(): Promise<never> {
  return Promise.reject(new DesktopBridgeError({ code: 'helper_unavailable', message: UNAVAILABLE_MESSAGE }))
}

/**
 * Stand-in for `window.sloDesktop` under `npm run dev:web`, where no preload runs. The helper
 * reports `offline` at once and every call fails with `helper_unavailable`, so the layout and
 * the offline banner still render for preview.
 */
export function createUnavailableBridge(): SloDesktopBridge {
  return {
    listSessions: rejectUnavailable,
    readSessionHistory: rejectUnavailable,
    followSessionHistory: rejectUnavailable,
    reconnect: rejectUnavailable,
    onHelperStatus: (listener: (status: 'connected' | 'offline') => void): (() => void) => {
      listener('offline')
      return (): void => undefined
    },
    sendPrompt: rejectUnavailable,
    getPromptReceipt: rejectUnavailable,
    listModels: rejectUnavailable,
    getSessionSettings: rejectUnavailable,
    requestSessionSettings: rejectUnavailable,
    getSettingsReceipt: rejectUnavailable,
    hideSession: rejectUnavailable,
    getPreferences: rejectUnavailable,
    savePreferences: rejectUnavailable,
    listHiddenSessions: rejectUnavailable,
    unhideSession: rejectUnavailable,
    startSession: rejectUnavailable,
    resumeSession: rejectUnavailable,
    stopSession: rejectUnavailable,
    copyText: rejectUnavailable,
    listNodes: rejectUnavailable,
    addRemoteNode: rejectUnavailable,
    removeRemoteNode: rejectUnavailable,
    connectRemoteNode: rejectUnavailable,
    disconnectRemoteNode: rejectUnavailable,
    onHostStopped: (): (() => void) => (): void => undefined,
    onNodeStatus: (): (() => void) => (): void => undefined,
    listProviderAuthentications: rejectUnavailable,
    startProviderSignIn: rejectUnavailable,
    submitAuthorizationResponse: rejectUnavailable,
    cancelProviderSignIn: rejectUnavailable,
    openAuthorizationPage: rejectUnavailable,
    copyAuthorizationLink: rejectUnavailable,
    onProviderSignInUpdate: (): (() => void) => (): void => undefined,
    // 114.a.4
    statWorkspacePaths: rejectUnavailable,
    listWorkspaceDirectory: rejectUnavailable,
    listWorkspaceFiles: rejectUnavailable,
    readWorkspaceFile: rejectUnavailable,
    // 114.a.5
    writeWorkspaceFile: rejectUnavailable,
    // 114.a.6
    readWorkspaceHeadText: rejectUnavailable,
    // 114.b.P
    listSlashCommands: rejectUnavailable,
    // 114.b.E
    readWorkspaceGitStatus: rejectUnavailable,
    // 114.b.S
    readSloSettings: rejectUnavailable,
    saveSloSettings: rejectUnavailable,
    revealSloSetting: rejectUnavailable,
    listUserSkills: rejectUnavailable,
    createUserSkill: rejectUnavailable,
    statUserSkillPaths: rejectUnavailable,
    listUserSkillDirectory: rejectUnavailable,
    listUserSkillFiles: rejectUnavailable,
    readUserSkillFile: rejectUnavailable,
    writeUserSkillFile: rejectUnavailable,
    // 114.b.S2
    listSloInstructions: rejectUnavailable,
    statSloInstructionPaths: rejectUnavailable,
    readSloInstructionFile: rejectUnavailable,
    writeSloInstructionFile: rejectUnavailable
  }
}
