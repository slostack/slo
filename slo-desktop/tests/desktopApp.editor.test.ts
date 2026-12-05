// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { DesktopBridgeError, type HistoryEventView, type NodeView, type ToolFileChange, type WorkspaceFile } from '../src/shared/contract'
import { FakeCodeEditorEngine } from './fixtures/fakeCodeEditorEngine'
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

/**
 * 114.a.5 journey: edit and ⌘S writes the file through the viewed session; an agent edit to an open file reloads it
 * when it is clean and raises the banner when it is dirty. The window's focus starts a poll at once, like the 5 s timer.
 */
describe('editing in the app (114.a.5)', () => {
  const APP_ID: string = `local:/work/slo:src/app.ts`

  async function openAppFile(): Promise<{ readonly scripted: ScriptedDesktopBridge; readonly engine: FakeCodeEditorEngine }> {
    const scripted: ScriptedDesktopBridge = await mountViewedSession()
    pressEnterWithDraft({ root: mounted!.root, text: '/code src/app.ts:40' })
    await vi.waitFor(() => expect(editorPanel().querySelector('.file-tab--active')).not.toBeNull())
    const engine: FakeCodeEditorEngine | null = FakeCodeEditorEngine.latest
    if (engine === null) throw new Error('The editor engine did not start')
    return { scripted, engine }
  }

  function pressSave(): void {
    editorPanel().querySelector('.file-tabs')?.dispatchEvent(new KeyboardEvent('keydown', { key: 's', metaKey: true, bubbles: true, cancelable: true }))
  }

  it('saves an edit with ⌘S through the viewed session and clears the dot', async () => {
    const { scripted, engine } = await openAppFile()

    engine.typeText({ documentId: APP_ID, text: `${APP_TEXT}\nconst added = 1` })
    await vi.waitFor(() => expect(editorPanel().querySelector('.file-tab__dirty')).not.toBeNull())
    pressSave()

    await vi.waitFor(() => expect(scripted.script.workspaceFiles['src/app.ts']).toBe(`${APP_TEXT}\nconst added = 1`))
    expect(scripted.callsTo('writeWorkspaceFile')[0].input).toMatchObject({ sessionId: SESSION_ID, nodeId: 'local', path: 'src/app.ts', precondition: 'version_matches' })
    await vi.waitFor(() => expect(editorPanel().querySelector('.file-tab__dirty')).toBeNull())
  })

  it('reloads an open clean file the agent changed, keeping the caret near the same content', async () => {
    const { scripted, engine } = await openAppFile()
    scripted.script.workspaceFiles['src/app.ts'] = `// agent header\n${APP_TEXT}`

    window.dispatchEvent(new Event('focus'))

    await vi.waitFor(() => expect(engine.readText({ documentId: APP_ID })).toBe(`// agent header\n${APP_TEXT}`))
    expect(editorPanel().querySelector<HTMLElement>('pre:not([hidden])')?.dataset.caretLine).toBe('41')
    expect(editorPanel().querySelector('.file-tab--active')?.getAttribute('data-status')).toBe('clean')
  })

  it('raises the conflict banner for an open dirty file the agent changed', async () => {
    const { scripted, engine } = await openAppFile()
    engine.typeText({ documentId: APP_ID, text: 'mine' })
    scripted.script.workspaceFiles['src/app.ts'] = 'agent'

    window.dispatchEvent(new Event('focus'))

    await vi.waitFor(() =>
      expect(editorPanel().querySelector('.editor-panel__banner')?.textContent).toContain('app.ts changed on disk (the agent may have edited it after you opened it).')
    )
    expect(engine.readText({ documentId: APP_ID })).toBe('mine')
  })
})

/**
 * 114.a.6 journey: the chat's entry points open the editor of the viewed session's worktree, "Open diff in editor"
 * shows HEAD beside the working tree, and an agent's edit result checks the open files at once (no poll, no focus).
 */
describe('open in editor from the chat (114.a.6)', () => {
  const APP_ID: string = 'local:/work/slo:src/app.ts'
  let sequence: number = 0

  function event(input: Pick<HistoryEventView, 'kind'> & Partial<HistoryEventView>): HistoryEventView {
    sequence += 1
    return {
      eventId: `event-${sequence}`,
      sequence,
      turnId: 'turn-1',
      iteration: 0,
      recordedAt: '2026-11-28T10:00:00Z',
      text: null,
      deltaKind: null,
      blockId: null,
      toolName: null,
      toolCallId: null,
      toolInputPreview: null,
      toolOutput: null,
      errorMessage: null,
      channelMessageId: null,
      resultText: null,
      commandStatus: null,
      restoreDraft: null,
      previousModelName: null,
      previousReasoningLevel: null,
      modelName: null,
      reasoningLevel: null,
      toolFileChange: null,
      ...input
    }
  }

  function toolEvents({ toolCallId, change }: { readonly toolCallId: string; readonly change: ToolFileChange }): HistoryEventView[] {
    return [
      event({ kind: 'tool_call', toolCallId, toolName: change.operation, toolInputPreview: JSON.stringify({ path: change.path }), toolFileChange: change }),
      event({ kind: 'tool_result', toolCallId, toolName: change.operation, toolOutput: `Applied 1 edit(s) to ${change.path}` })
    ]
  }

  async function mountWithHistory({ events }: { readonly events: HistoryEventView[] }): Promise<ScriptedDesktopBridge> {
    sequence = 0
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [buildSidebarSession({ sessionId: SESSION_ID, label: 'Refactor parser', availability: 'live' })],
      preferences: { selectedSessionId: SESSION_ID, sidebarWidthPx: 300 }
    })
    scripted.script.workspaceFiles = { 'src/app.ts': APP_TEXT }
    scripted.script.headFiles = { 'src/app.ts': 'const line1 = 0\n' }
    scripted.script.historyEvents = { [SESSION_ID]: events }
    mounted = mountDesktopApp({ bridge: scripted.bridge })
    await vi.waitFor(() => expect(composerTextarea(mounted!.root).disabled).toBe(false))
    return scripted
  }

  function chat(): HTMLElement {
    const element: HTMLElement | null = mounted!.root.querySelector('.transcript')
    if (element === null) throw new Error('The chat is not mounted')
    return element
  }

  function shownDocument(): HTMLElement | null {
    return editorPanel().querySelector<HTMLElement>('pre[data-document-id]:not([hidden])')
  }

  it('opens the file of a snippet card at its fence line', async () => {
    const scripted: ScriptedDesktopBridge = await mountWithHistory({ events: [event({ kind: 'assistant_message', text: '```ts src/app.ts:40\nconst line40 = 40\n```' })] })
    await vi.waitFor(() => expect(chat().querySelector('.codecard [data-action="open-in-editor"]')).not.toBeNull())

    chat().querySelector<HTMLButtonElement>('.codecard [data-action="open-in-editor"]')?.click()

    await vi.waitFor(() => expect(shownDocument()?.dataset.revealedLine).toBe('40'))
    expect(editorPanel().hidden).toBe(false)
    expect(scripted.callsTo('readWorkspaceFile')[0].input).toEqual({ sessionId: SESSION_ID, nodeId: 'local', path: 'src/app.ts' })
  })

  it('shows HEAD beside the working tree from a write row diff header', async () => {
    const scripted: ScriptedDesktopBridge = await mountWithHistory({
      events: toolEvents({ toolCallId: 'call-write', change: { operation: 'write', path: 'src/app.ts', content: APP_TEXT } })
    })
    await vi.waitFor(() => expect(chat().querySelector('.diff-file__head [data-mode="diff"]')).not.toBeNull())

    chat().querySelector<HTMLButtonElement>('.diff-file__head [data-mode="diff"]')?.click()

    await vi.waitFor(() => expect(editorPanel().querySelector('.fake-diff:not([hidden])')).not.toBeNull())
    expect(editorPanel().querySelector('.fake-diff [data-side="original"]')?.textContent).toBe('const line1 = 0\n')
    expect(editorPanel().querySelector('.fake-diff [data-side="modified"]')?.textContent).toBe(APP_TEXT)
    expect(editorPanel().querySelector('.editor-panel__diffbar-title')?.textContent).toBe('src/app.ts: HEAD ↔ Working tree')
    expect(scripted.callsTo('readWorkspaceHeadText')[0].input).toEqual({ sessionId: SESSION_ID, nodeId: 'local', path: 'src/app.ts' })
  })

  it('opens the file of an edit row from its header', async () => {
    await mountWithHistory({
      events: toolEvents({ toolCallId: 'call-edit', change: { operation: 'edit', path: 'src/app.ts', edits: [{ oldText: 'x', newText: 'const line2 = 2' }] } })
    })
    await vi.waitFor(() => expect(chat().querySelector('summary [data-action="open-in-editor"]')).not.toBeNull())

    chat().querySelector<HTMLButtonElement>('summary [data-action="open-in-editor"]')?.click()

    await vi.waitFor(() => expect(shownDocument()?.dataset.documentId).toBe(APP_ID))
  })

  it('reloads an open clean file as soon as the agent edit result arrives, without a poll or focus', async () => {
    const scripted: ScriptedDesktopBridge = await mountWithHistory({ events: [] })
    pressEnterWithDraft({ root: mounted!.root, text: '/code src/app.ts' })
    await vi.waitFor(() => expect(shownDocument()?.dataset.documentId).toBe(APP_ID))
    const engine: FakeCodeEditorEngine = FakeCodeEditorEngine.latest!
    await vi.waitFor(() => expect(scripted.openFollowSessionIds()).toContain(SESSION_ID))
    const statsBefore: number = scripted.callsTo('statWorkspacePaths').length

    scripted.script.workspaceFiles['src/app.ts'] = `// agent\n${APP_TEXT}`
    sequence = 100
    scripted.emitFollowUpdateTo({
      sessionId: SESSION_ID,
      update: {
        kind: 'history_events',
        page: {
          sessionId: SESSION_ID,
          events: toolEvents({ toolCallId: 'call-live', change: { operation: 'edit', path: 'src/app.ts', edits: [{ oldText: 'a', newText: '// agent' }] } }),
          lastSequence: 102,
          revision: 'rev-2',
          earlierOmitted: false
        },
        error: null
      }
    })

    await vi.waitFor(() => expect(engine.readText({ documentId: APP_ID })).toBe(`// agent\n${APP_TEXT}`))
    expect(scripted.callsTo('statWorkspacePaths').length).toBe(statsBefore + 1)
  })

  it('raises the conflict banner at once when the agent edits an open dirty file', async () => {
    const scripted: ScriptedDesktopBridge = await mountWithHistory({ events: [] })
    pressEnterWithDraft({ root: mounted!.root, text: '/code src/app.ts' })
    await vi.waitFor(() => expect(shownDocument()?.dataset.documentId).toBe(APP_ID))
    const engine: FakeCodeEditorEngine = FakeCodeEditorEngine.latest!
    await vi.waitFor(() => expect(scripted.openFollowSessionIds()).toContain(SESSION_ID))
    engine.typeText({ documentId: APP_ID, text: 'mine' })

    scripted.script.workspaceFiles['src/app.ts'] = 'agent'
    sequence = 100
    scripted.emitFollowUpdateTo({
      sessionId: SESSION_ID,
      update: {
        kind: 'history_events',
        page: {
          sessionId: SESSION_ID,
          events: toolEvents({ toolCallId: 'call-live', change: { operation: 'write', path: 'src/app.ts', content: 'agent' } }),
          lastSequence: 102,
          revision: 'rev-2',
          earlierOmitted: false
        },
        error: null
      }
    })

    await vi.waitFor(() => expect(editorPanel().querySelector('.editor-panel__banner')?.getAttribute('data-banner-kind')).toBe('conflict'))
    expect(engine.readText({ documentId: APP_ID })).toBe('mine')
  })

  // 114.b.E
  it('reads the git status again when the agent changes a file of the shown worktree', async () => {
    const scripted: ScriptedDesktopBridge = await mountWithHistory({ events: [] })
    scripted.script.gitBranch = 'main'
    pressEnterWithDraft({ root: mounted!.root, text: '/code src/app.ts' })
    await vi.waitFor(() => expect(scripted.callsTo('readWorkspaceGitStatus')).toHaveLength(1))
    await vi.waitFor(() => expect(scripted.openFollowSessionIds()).toContain(SESSION_ID))

    scripted.script.workspaceFiles['src/new.ts'] = 'agent\n'
    sequence = 100
    scripted.emitFollowUpdateTo({
      sessionId: SESSION_ID,
      update: {
        kind: 'history_events',
        page: {
          sessionId: SESSION_ID,
          events: toolEvents({ toolCallId: 'call-live', change: { operation: 'write', path: 'src/new.ts', content: 'agent\n' } }),
          lastSequence: 102,
          revision: 'rev-2',
          earlierOmitted: false
        },
        error: null
      }
    })

    await vi.waitFor(() => expect(scripted.callsTo('readWorkspaceGitStatus')).toHaveLength(2))
  })
})

describe('the worktree git status and the status bar in the app (114.b.E)', () => {
  it('copies the worktree path from the editor header through the bridge, as the chat header does', async () => {
    const scripted: ScriptedDesktopBridge = await mountViewedSession()
    pressEnterWithDraft({ root: mounted!.root, text: '/code src/app.ts' })
    await vi.waitFor(() => expect(editorPanel().querySelector('.editor-panel__location')?.textContent).toContain('/work/slo'))
    const copyPathButton: HTMLButtonElement = editorPanel().querySelector<HTMLButtonElement>('.editor-panel__head button[data-panel-action="copy-path"]')!
    expect(copyPathButton.textContent).toBe('Copy path')

    copyPathButton.click()

    await vi.waitFor(() => expect(scripted.callsTo('copyText').map((call) => call.input)).toEqual([{ text: '/work/slo' }]))
    await vi.waitFor(() => expect(copyPathButton.textContent).toBe('Copied'))
  })

  it('shows the branch, lists the changes and opens the HEAD diff of a chosen change', async () => {
    const scripted: ScriptedDesktopBridge = await mountViewedSession()
    scripted.script.gitBranch = 'feat/grace-window'
    scripted.script.headFiles = { 'src/app.ts': 'const line1 = 0\n', 'src/auth/session.ts': 'export {}\n' }

    pressEnterWithDraft({ root: mounted!.root, text: '/code src/auth/session.ts' })

    await vi.waitFor(() => expect(editorPanel().querySelector('.editor-panel__location')?.textContent).toBe('/work/slo · feat/grace-window'))
    expect(scripted.callsTo('readWorkspaceGitStatus')[0].input).toEqual({ sessionId: SESSION_ID, nodeId: 'local' })
    editorPanel().querySelector<HTMLElement>('[data-sidebar-view="changes"]')?.click()
    await vi.waitFor(() => expect(editorPanel().querySelector('.changes-list__row[data-path="src/app.ts"]')).not.toBeNull())

    editorPanel().querySelector<HTMLElement>('.changes-list__row[data-path="src/app.ts"]')?.click()

    await vi.waitFor(() => expect(editorPanel().querySelector('.fake-diff:not([hidden])')).not.toBeNull())
    expect(editorPanel().querySelector('.fake-diff [data-side="original"]')?.textContent).toBe('const line1 = 0\n')
    expect(editorPanel().querySelector('.fake-diff [data-side="modified"]')?.textContent).toBe(APP_TEXT)
    expect(editorPanel().querySelector('.editor-panel__diffbar-title')?.textContent).toBe('src/app.ts: HEAD ↔ Working tree')
  })

  it('asks for the git status once per showing, not on every file opened from the panel', async () => {
    const scripted: ScriptedDesktopBridge = await mountViewedSession()
    scripted.script.gitBranch = 'main'
    pressEnterWithDraft({ root: mounted!.root, text: '/code src/app.ts' })
    await vi.waitFor(() => expect(scripted.callsTo('readWorkspaceGitStatus')).toHaveLength(1))

    pressEnterWithDraft({ root: mounted!.root, text: '/code src/auth/session.ts' })
    await vi.waitFor(() => expect(editorPanel().querySelector('.file-tab--active')?.textContent).toContain('session.ts'))

    expect(scripted.callsTo('readWorkspaceGitStatus')).toHaveLength(1)
  })

  it('shows the status bar of the opened file at the requested line', async () => {
    await mountViewedSession()

    pressEnterWithDraft({ root: mounted!.root, text: '/code src/app.ts:40' })

    await vi.waitFor(() => expect(editorPanel().querySelector('.editor-status-bar__item')?.textContent).toBe('Ln 40, Col 1'))
    expect([...editorPanel().querySelectorAll('.editor-status-bar__item')].map((item: Element) => item.textContent)).toEqual([
      'Ln 40, Col 1',
      'Spaces: 4',
      'UTF-8',
      'LF',
      'TypeScript',
      'Local · ⌘S save'
    ])
  })
})
