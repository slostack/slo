// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { LOCAL_NODE_ID, type StatWorkspacePathsInput, type WorkspaceFile, type WorkspacePathInput, type WorkspaceStatItem } from '../src/shared/contract'
import { EditorWorkspace } from '../src/renderer/src/editor/editorWorkspace'
import { WORKSPACE_POLL_INTERVAL_MS, WorkspaceChangeWatcher } from '../src/renderer/src/editor/workspaceChangeWatcher'
import { WorkspaceClient } from '../src/renderer/src/editor/workspaceClient'
import { FakeCodeEditorEngine } from './fixtures/fakeCodeEditorEngine'
import { createScriptedBridge, type ScriptedDesktopBridge } from './fixtures/scriptedDesktopBridge'

/**
 * 114.a.5 §6.6: open files are polled every 5 s while the panel is visible and the window focused; a clean file
 * reloads, a dirty one gets the banner, and stale answers never win. A real EditorWorkspace over the real
 * WorkspaceClient; the scripted bridge is the process boundary and the jsdom engine stands in for Monaco.
 */

const SESSION_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f61'
const KEY: string = `${LOCAL_NODE_ID}:/work/slo`
const APP_ID: string = `${KEY}:src/app.ts`
const APP_TEXT: string = Array.from({ length: 20 }, (_unused: unknown, index: number) => `line ${index + 1}`).join('\n')

let scripted: ScriptedDesktopBridge
let engine: FakeCodeEditorEngine
let workspace: EditorWorkspace
let watcher: WorkspaceChangeWatcher
let isPanelVisible: boolean

beforeEach(async () => {
  vi.useFakeTimers()
  scripted = createScriptedBridge({ sessions: [] })
  scripted.script.workspaceFiles = { 'src/app.ts': APP_TEXT, 'src/b.ts': 'b\n', 'src/c.ts': 'c\n' }
  engine = new FakeCodeEditorEngine()
  await engine.start({ host: document.body })
  const client: WorkspaceClient = new WorkspaceClient({ bridge: scripted.bridge, sessionId: SESSION_ID, nodeId: LOCAL_NODE_ID })
  workspace = new EditorWorkspace({ key: KEY, files: client, listing: client, engine, nodeLabel: 'Local' })
  await workspace.open({ path: 'src/app.ts' })
  isPanelVisible = true
  watcher = new WorkspaceChangeWatcher({ isPanelVisible: () => isPanelVisible, checkDisk: () => workspace.checkDisk() })
  watcher.start()
})

afterEach(() => {
  watcher.dispose()
  engine.dispose()
  vi.useRealTimers()
  document.body.replaceChildren()
})

function focusWindow(): void {
  window.dispatchEvent(new Event('focus'))
}

function statCount(): number {
  return scripted.callsTo('statWorkspacePaths').length
}

function readCount(): number {
  return scripted.callsTo('readWorkspaceFile').length
}

/** A promise the test resolves when it wants the gated bridge call to answer. */
function gate(): { readonly opened: Promise<void>; readonly open: () => void } {
  let open: () => void = (): void => undefined
  const opened: Promise<void> = new Promise<void>((resolve) => {
    open = resolve
  })
  return { opened, open }
}

describe('WorkspaceChangeWatcher (114.a.5 §6.6)', () => {
  it('polls every 5 s only while the panel is visible and the window focused, and on focus', async () => {
    await vi.advanceTimersByTimeAsync(WORKSPACE_POLL_INTERVAL_MS)
    expect(statCount()).toBe(0)

    focusWindow()
    await vi.waitFor(() => expect(statCount()).toBe(1))
    await vi.advanceTimersByTimeAsync(WORKSPACE_POLL_INTERVAL_MS)
    expect(statCount()).toBe(2)

    isPanelVisible = false
    await vi.advanceTimersByTimeAsync(WORKSPACE_POLL_INTERVAL_MS)
    expect(statCount()).toBe(2)

    window.dispatchEvent(new Event('blur'))
    isPanelVisible = true
    await vi.advanceTimersByTimeAsync(WORKSPACE_POLL_INTERVAL_MS)
    expect(statCount()).toBe(2)
  })

  it('asks one stat for every open path', async () => {
    await workspace.open({ path: 'src/b.ts' })
    await workspace.open({ path: 'src/c.ts' })

    focusWindow()

    await vi.waitFor(() => expect(statCount()).toBe(1))
    expect(scripted.callsTo('statWorkspacePaths')[0].input).toEqual({
      sessionId: SESSION_ID,
      nodeId: LOCAL_NODE_ID,
      paths: ['src/app.ts', 'src/b.ts', 'src/c.ts']
    })
  })

  it('reloads a clean file once when the agent changes it, keeping the caret near the same content', async () => {
    engine.revealLine({ documentId: APP_ID, line: 10 })
    const agentText: string = `// header\n// added by the agent\n${APP_TEXT}`
    scripted.script.workspaceFiles['src/app.ts'] = agentText

    focusWindow()
    await vi.waitFor(() => expect(engine.readText({ documentId: APP_ID })).toBe(agentText))
    await vi.advanceTimersByTimeAsync(WORKSPACE_POLL_INTERVAL_MS)

    expect(readCount()).toBe(2)
    expect(workspace.activeDocument()?.status).toEqual({ kind: 'clean' })
    expect(document.querySelector<HTMLElement>(`[data-document-id="${APP_ID}"]`)?.dataset.caretLine).toBe('12')
  })

  it('shows the conflict banner state at once for a dirty file', async () => {
    engine.typeText({ documentId: APP_ID, text: `${APP_TEXT}\nmine` })
    workspace.contentChanged({ documentId: APP_ID })
    scripted.script.workspaceFiles['src/app.ts'] = `${APP_TEXT}\nagent`

    focusWindow()

    await vi.waitFor(() => expect(workspace.activeDocument()?.status.kind).toBe('conflict'))
    expect(engine.readText({ documentId: APP_ID })).toBe(`${APP_TEXT}\nmine`)
  })

  it('drops a stat answer sent for a version the document no longer has', async () => {
    engine.typeText({ documentId: APP_ID, text: 'saved by me\n' })
    workspace.contentChanged({ documentId: APP_ID })
    const statGate = gate()
    const answerAtSend = scripted.script.statWorkspacePaths
    scripted.script.statWorkspacePaths = async (input: StatWorkspacePathsInput): Promise<WorkspaceStatItem[]> => {
      const items: WorkspaceStatItem[] = await answerAtSend(input)
      await statGate.opened
      return items
    }
    focusWindow()
    await vi.waitFor(() => expect(statCount()).toBe(1))

    await workspace.save({ documentId: APP_ID })
    statGate.open()
    await vi.advanceTimersByTimeAsync(0)

    expect(workspace.activeDocument()?.status).toEqual({ kind: 'clean' })
    expect(readCount()).toBe(1)
  })

  it('turns a reload that arrives after the user typed into a conflict, not a replace', async () => {
    const readGate = gate()
    const readAtSend = scripted.script.readWorkspaceFile
    scripted.script.readWorkspaceFile = async (input: WorkspacePathInput): Promise<WorkspaceFile> => {
      const file: WorkspaceFile = await readAtSend(input)
      await readGate.opened
      return file
    }
    scripted.script.workspaceFiles['src/app.ts'] = 'agent\n'
    focusWindow()
    await vi.waitFor(() => expect(readCount()).toBe(2))

    engine.typeText({ documentId: APP_ID, text: `${APP_TEXT}\ntyped` })
    workspace.contentChanged({ documentId: APP_ID })
    readGate.open()

    await vi.waitFor(() => expect(workspace.activeDocument()?.status.kind).toBe('conflict'))
    expect(engine.readText({ documentId: APP_ID })).toBe(`${APP_TEXT}\ntyped`)
  })

  it('stops polling once disposed', async () => {
    watcher.dispose()

    focusWindow()
    await vi.advanceTimersByTimeAsync(WORKSPACE_POLL_INTERVAL_MS * 2)

    expect(statCount()).toBe(0)
  })
})

/** 114.a.6 S6-0: an agent's edit or write result asks for a check at once, without waiting for the poll. */
describe('WorkspaceChangeWatcher after an agent change (114.a.6)', () => {
  it('checks at once even while the window is not focused, but not while the panel is hidden', async () => {
    scripted.script.workspaceFiles['src/app.ts'] = 'agent\n'

    isPanelVisible = false
    await watcher.checkAfterChange()
    expect(statCount()).toBe(0)

    isPanelVisible = true
    await watcher.checkAfterChange()

    expect(statCount()).toBe(1)
    expect(engine.readText({ documentId: APP_ID })).toBe('agent\n')
  })

  it('checks once more after a check that was already running, whose stat may predate the change', async () => {
    const statGate = gate()
    const answer = scripted.script.statWorkspacePaths
    scripted.script.statWorkspacePaths = async (input: StatWorkspacePathsInput): Promise<WorkspaceStatItem[]> => {
      const items: WorkspaceStatItem[] = await answer(input)
      await statGate.opened
      return items
    }
    focusWindow()
    await vi.waitFor(() => expect(statCount()).toBe(1))

    scripted.script.workspaceFiles['src/app.ts'] = 'agent\n'
    const afterChange: Promise<void> = watcher.checkAfterChange()
    statGate.open()
    await afterChange

    expect(statCount()).toBe(2)
    expect(engine.readText({ documentId: APP_ID })).toBe('agent\n')
  })
})
