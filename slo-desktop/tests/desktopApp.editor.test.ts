// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { DesktopBridgeError, type NodeView, type WorkspaceFile } from '../src/shared/contract'
import {
  buildLocalNodeView,
  buildSidebarSession,
  composerTextarea,
  createScriptedBridge,
  mountDesktopApp,
  pressEnterWithDraft,
  type MountedDesktopApp,
  type ScriptedDesktopBridge
} from './fixtures/scriptedDesktopBridge'

// Monaco does not run under jsdom; the app draws files with the jsdom stand-in instead.
vi.mock('../src/renderer/src/editor/monaco/monacoEngine', async () => ({
  MonacoEngine: (await import('./fixtures/fakeCodeEditorEngine')).FakeCodeEditorEngine
}))

/**
 * 114.a.4 journey: `/code path:line` typed in the composer opens the read-only editor for the viewed session,
 * on its node, and never reaches the session. The renderer runs for real; the scripted bridge is the process
 * boundary.
 */

const SESSION_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f91'
const REMOTE_NODE_ID: string = '0b7e6c52-9f1a-4d4e-8c2b-3a5f6e7d8c90'
const APP_TEXT: string = Array.from({ length: 80 }, (_unused: unknown, index: number) => `const line${index + 1} = ${index + 1}`).join('\n')

let mounted: MountedDesktopApp | null = null

afterEach(() => {
  mounted?.dispose()
  mounted = null
})

async function mountViewedSession({ nodeId }: { readonly nodeId?: string } = {}): Promise<ScriptedDesktopBridge> {
  const scripted: ScriptedDesktopBridge = createScriptedBridge({
    sessions: [buildSidebarSession({ sessionId: SESSION_ID, label: 'Refactor parser', availability: 'live', nodeId })],
    preferences: { selectedSessionId: nodeId === undefined ? SESSION_ID : null, sidebarWidthPx: 300 }
  })
  scripted.script.workspaceFiles = { 'src/app.ts': APP_TEXT, 'src/auth/session.ts': 'export {}\n' }
  if (nodeId !== undefined) scripted.script.nodes = [buildLocalNodeView(), buildRemoteNodeView({ nodeId })]
  mounted = mountDesktopApp({ bridge: scripted.bridge })
  if (nodeId !== undefined) {
    await vi.waitFor(() => expect(mounted!.root.querySelector(`[data-session-id="${SESSION_ID}"]`)).not.toBeNull())
    mounted.root.querySelector<HTMLElement>(`[data-session-id="${SESSION_ID}"]`)?.click()
  }
  await vi.waitFor(() => expect(composerTextarea(mounted!.root).disabled).toBe(false))
  return scripted
}

function buildRemoteNodeView({ nodeId }: { readonly nodeId: string }): NodeView {
  return { nodeId, kind: 'ssh', label: 'devbox', target: 'devbox.test', state: 'connected', failure: null, nextAttemptAt: null, sessionsReadAt: null }
}

function editorPanel(): HTMLElement {
  const panel: HTMLElement | null = mounted!.root.querySelector('.editor-panel')
  if (panel === null) throw new Error('The editor panel is not mounted')
  return panel
}

function toastText(): string {
  return mounted!.root.querySelector('.toast')?.textContent ?? ''
}

describe('/code opens the read-only editor (114.a.4)', () => {
  it('reads the file for the viewed session, shows the panel at line 40, and sends nothing to the session', async () => {
    const scripted: ScriptedDesktopBridge = await mountViewedSession()

    pressEnterWithDraft({ root: mounted!.root, text: '/code src/app.ts:40' })

    await vi.waitFor(() => expect(editorPanel().hidden).toBe(false))
    expect(scripted.callsTo('readWorkspaceFile').map((call) => call.input)).toEqual([
      { sessionId: SESSION_ID, nodeId: 'local', path: 'src/app.ts' }
    ])
    const shown: HTMLElement | null = editorPanel().querySelector('pre:not([hidden])')
    expect(shown?.textContent).toBe(APP_TEXT)
    expect(shown?.dataset.revealedLine).toBe('40')
    expect(editorPanel().querySelector('.file-tab--active')?.textContent).toContain('app.ts')
    expect(toastText()).toContain('Opened src/app.ts at line 40 in the editor.')
    expect(scripted.callsTo('sendPrompt')).toEqual([])
  })

  it('asks the helper of the viewed session node when the session runs on a remote node', async () => {
    const scripted: ScriptedDesktopBridge = await mountViewedSession({ nodeId: REMOTE_NODE_ID })

    pressEnterWithDraft({ root: mounted!.root, text: '/code src/auth/session.ts' })

    await vi.waitFor(() => expect(editorPanel().hidden).toBe(false))
    expect(scripted.callsTo('readWorkspaceFile')[0].input).toEqual({ sessionId: SESSION_ID, nodeId: REMOTE_NODE_ID, path: 'src/auth/session.ts' })
  })

  it('answers a bare /code with the usage notice and opens nothing', async () => {
    const scripted: ScriptedDesktopBridge = await mountViewedSession()

    pressEnterWithDraft({ root: mounted!.root, text: '/code' })

    await vi.waitFor(() => expect(toastText()).toContain('Usage: /code <path>[:line] (quote paths containing spaces).'))
    expect(editorPanel().hidden).toBe(true)
    expect(scripted.callsTo('readWorkspaceFile')).toEqual([])
    expect(scripted.callsTo('sendPrompt')).toEqual([])
  })

  it('shows the helper refusal and keeps the panel closed for a path outside the worktree', async () => {
    await mountViewedSession()

    pressEnterWithDraft({ root: mounted!.root, text: '/code ../secret.txt' })

    await vi.waitFor(() => expect(toastText()).toContain("This path is outside the session's worktree."))
    expect(editorPanel().hidden).toBe(true)
  })

  it('tells the user the node is too old and keeps the panel closed', async () => {
    const scripted: ScriptedDesktopBridge = await mountViewedSession()
    scripted.script.readWorkspaceFile = async (): Promise<WorkspaceFile> => {
      throw new DesktopBridgeError({ code: 'workspace_unsupported', message: 'Too old.' })
    }

    pressEnterWithDraft({ root: mounted!.root, text: '/code src/app.ts' })

    await vi.waitFor(() => expect(toastText()).toContain('The Slo on Local is too old for the editor. Update Slo there to use it.'))
    expect(editorPanel().hidden).toBe(true)
  })

  it('shows a folder in the explorer instead of opening a tab', async () => {
    await mountViewedSession()

    pressEnterWithDraft({ root: mounted!.root, text: '/code src/auth' })

    await vi.waitFor(() => expect(editorPanel().querySelector('.file-explorer__row--revealed')?.getAttribute('data-path')).toBe('src/auth'))
    expect(editorPanel().querySelectorAll('.file-tab')).toHaveLength(0)
  })

  it('opens a file chosen in the explorer', async () => {
    const scripted: ScriptedDesktopBridge = await mountViewedSession()
    pressEnterWithDraft({ root: mounted!.root, text: '/code src/app.ts' })
    await vi.waitFor(() => expect(editorPanel().querySelector('[data-path="src"]')).not.toBeNull())

    editorPanel().querySelector<HTMLElement>('[data-path="src"]')?.click()
    await vi.waitFor(() => expect(editorPanel().querySelector('[data-path="src/auth"]')).not.toBeNull())
    editorPanel().querySelector<HTMLElement>('[data-path="src/auth"]')?.click()
    await vi.waitFor(() => expect(editorPanel().querySelector('[data-path="src/auth/session.ts"]')).not.toBeNull())
    editorPanel().querySelector<HTMLElement>('[data-path="src/auth/session.ts"]')?.click()

    await vi.waitFor(() => expect(editorPanel().querySelectorAll('.file-tab')).toHaveLength(2))
    expect(scripted.callsTo('readWorkspaceFile').at(-1)?.input).toEqual({ sessionId: SESSION_ID, nodeId: 'local', path: 'src/auth/session.ts' })
  })
})
