// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { DesktopBridgeError, LOCAL_NODE_ID, type FileVersion, type WriteWorkspaceFileInput } from '../src/shared/contract'
import { EditorPanel } from '../src/renderer/src/editor/editorPanel'
import { EditorWorkspace } from '../src/renderer/src/editor/editorWorkspace'
import { WorkspaceClient } from '../src/renderer/src/editor/workspaceClient'
import { FakeCodeEditorEngine } from './fixtures/fakeCodeEditorEngine'
import { createScriptedBridge, scriptedVersionOf, type ScriptedDesktopBridge } from './fixtures/scriptedDesktopBridge'

/**
 * 114.a.5 §6.6, §6.10: ⌘S, the dirty dot, the conflict and deleted banners, closing unsaved text, and a disconnected
 * node. The panel, the workspace and its documents run for real; the scripted bridge stands in for the process
 * boundary (its write honours the precondition like the helper) and the jsdom engine for Monaco.
 */

const SESSION_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f61'
const KEY: string = 'local:/work/slo'
const A_ID: string = `${KEY}:src/a.ts`
const LOADED_TEXT: string = 'const a = 1\n'

let scripted: ScriptedDesktopBridge
let panel: EditorPanel
let workspace: EditorWorkspace
let engine: FakeCodeEditorEngine
let isConnected: boolean

beforeEach(async () => {
  scripted = createScriptedBridge({ sessions: [] })
  scripted.script.workspaceFiles = { 'src/a.ts': LOADED_TEXT, 'src/b.ts': 'b\n' }
  isConnected = true
  panel = new EditorPanel({ onOpenFile: (): void => undefined, viewportWidthPx: (): number => 1_000 })
  document.body.append(panel.element)
  engine = new FakeCodeEditorEngine()
  await engine.start({ host: panel.surfaceHost() })
  const client: WorkspaceClient = new WorkspaceClient({ bridge: scripted.bridge, sessionId: SESSION_ID, nodeId: LOCAL_NODE_ID })
  workspace = new EditorWorkspace({
    key: KEY,
    files: client,
    listing: client,
    engine,
    nodeLabel: 'devbox',
    isConnected: (): boolean => isConnected,
    onDocumentsChanged: (): void => panel.render()
  })
  engine.onDidChangeContent(({ documentId }) => workspace.contentChanged({ documentId }))
  await workspace.open({ path: 'src/b.ts' })
  await workspace.open({ path: 'src/a.ts' })
  panel.showWorkspace({ workspace })
  panel.open()
})

afterEach(() => {
  engine.dispose()
  document.body.replaceChildren()
})

function type({ text }: { readonly text: string }): void {
  engine.typeText({ documentId: A_ID, text })
}

function pressOnPanel({ key }: { readonly key: string }): void {
  panel.element.querySelector('.file-tabs')?.dispatchEvent(new KeyboardEvent('keydown', { key, metaKey: true, bubbles: true, cancelable: true }))
}

function tabOf({ name }: { readonly name: string }): HTMLElement {
  const tab: HTMLElement | undefined = [...panel.element.querySelectorAll<HTMLElement>('.file-tab')].find(
    (candidate: HTMLElement) => candidate.querySelector('.file-tab__name')?.textContent === name
  )
  if (tab === undefined) throw new Error(`No tab ${name}`)
  return tab
}

function bannerText(): string {
  const banner: HTMLElement | null = panel.element.querySelector('.editor-panel__banner')
  return banner === null || banner.hidden ? '' : (banner.querySelector('.editor-panel__banner-text')?.textContent ?? '')
}

function clickBanner({ action }: { readonly action: string }): void {
  const button: HTMLButtonElement | null = panel.element.querySelector(`[data-banner-action="${action}"]`)
  if (button === null) throw new Error(`No banner button ${action}`)
  button.click()
}

function writes(): WriteWorkspaceFileInput[] {
  return scripted.callsTo('writeWorkspaceFile').map((call) => call.input as WriteWorkspaceFileInput)
}

async function agentEditsAndUserSaves({ agentText }: { readonly agentText: string }): Promise<void> {
  type({ text: 'const mine = 1\n' })
  scripted.script.workspaceFiles['src/a.ts'] = agentText
  pressOnPanel({ key: 's' })
  await vi.waitFor(() => expect(tabOf({ name: 'a.ts' }).dataset.status).toBe('conflict'))
}

describe('saving from the editor panel (114.a.5)', () => {
  it('marks an edit with a dot and saves it with ⌘S against the version it loaded', async () => {
    type({ text: 'const a = 2\n' })
    expect(tabOf({ name: 'a.ts' }).querySelector('.file-tab__dirty')).not.toBeNull()

    pressOnPanel({ key: 's' })

    await vi.waitFor(() => expect(tabOf({ name: 'a.ts' }).querySelector('.file-tab__dirty')).toBeNull())
    expect(writes()).toEqual([
      {
        sessionId: SESSION_ID,
        nodeId: LOCAL_NODE_ID,
        path: 'src/a.ts',
        text: 'const a = 2\n',
        precondition: 'version_matches',
        expectedVersion: scriptedVersionOf({ text: LOADED_TEXT })
      }
    ])
    expect(scripted.script.workspaceFiles['src/a.ts']).toBe('const a = 2\n')
  })

  it('is clean again after undoing back to the saved text, and saves nothing then', () => {
    type({ text: 'const a = 2\n' })
    engine.undo({ documentId: A_ID })

    pressOnPanel({ key: 's' })

    expect(tabOf({ name: 'a.ts' }).querySelector('.file-tab__dirty')).toBeNull()
    expect(writes()).toEqual([])
  })

  it('saves when Monaco reports ⌘S typed inside the editor', async () => {
    const unsubscribe = engine.onSaveRequested(({ documentId }) => void workspace.save({ documentId }))
    type({ text: 'const a = 3\n' })

    engine.requestSave({ documentId: A_ID })

    await vi.waitFor(() => expect(scripted.script.workspaceFiles['src/a.ts']).toBe('const a = 3\n'))
    unsubscribe()
  })

  it('shows the conflict banner when the agent edited the file, and never overwrites without Overwrite', async () => {
    await agentEditsAndUserSaves({ agentText: 'const agent = 1\n' })

    expect(bannerText()).toBe('a.ts changed on disk (the agent may have edited it after you opened it).')
    expect([...panel.element.querySelectorAll('.editor-panel__banner-action')].map((button) => button.textContent)).toEqual(['Overwrite', 'Reload'])
    pressOnPanel({ key: 's' })
    expect(scripted.script.workspaceFiles['src/a.ts']).toBe('const agent = 1\n')
    expect(writes()).toHaveLength(1)
  })

  it('Overwrite writes the buffer against the disk version the banner named', async () => {
    await agentEditsAndUserSaves({ agentText: 'const agent = 1\n' })

    clickBanner({ action: 'overwrite' })

    await vi.waitFor(() => expect(scripted.script.workspaceFiles['src/a.ts']).toBe('const mine = 1\n'))
    expect(writes().at(-1)).toMatchObject({ precondition: 'version_matches', expectedVersion: scriptedVersionOf({ text: 'const agent = 1\n' }) })
    await vi.waitFor(() => expect(tabOf({ name: 'a.ts' }).dataset.status).toBe('clean'))
  })

  it('Overwrite after a second agent edit is a new conflict, never a silent loss', async () => {
    await agentEditsAndUserSaves({ agentText: 'const agent = 1\n' })
    scripted.script.workspaceFiles['src/a.ts'] = 'const agent = 2\n'

    clickBanner({ action: 'overwrite' })

    await vi.waitFor(() => expect(writes()).toHaveLength(2))
    await vi.waitFor(() => expect(tabOf({ name: 'a.ts' }).dataset.status).toBe('conflict'))
    expect(scripted.script.workspaceFiles['src/a.ts']).toBe('const agent = 2\n')
  })

  it('Reload asks before discarding unsaved text, then shows the disk text', async () => {
    await agentEditsAndUserSaves({ agentText: 'const agent = 1\n' })

    clickBanner({ action: 'reload' })
    expect(bannerText()).toBe('Discard your changes to a.ts?')
    clickBanner({ action: 'confirm_discard' })

    await vi.waitFor(() => expect(engine.readText({ documentId: A_ID })).toBe('const agent = 1\n'))
    expect(tabOf({ name: 'a.ts' }).dataset.status).toBe('clean')
    expect(bannerText()).toBe('')
  })

  it('keeps the buffer of a file deleted on disk and recreates it on the next save', async () => {
    type({ text: 'const mine = 1\n' })
    delete scripted.script.workspaceFiles['src/a.ts']
    await workspace.checkDisk()
    expect(bannerText()).toBe('a.ts was deleted on disk.')

    clickBanner({ action: 'keep_buffer' })
    await vi.waitFor(() => expect(tabOf({ name: 'a.ts' }).dataset.status).toBe('dirty'))
    pressOnPanel({ key: 's' })

    await vi.waitFor(() => expect(scripted.script.workspaceFiles['src/a.ts']).toBe('const mine = 1\n'))
    expect(writes().at(-1)).toMatchObject({ precondition: 'must_not_exist' })
  })

  it('keeps the buffer and the dot when a save fails for another reason', async () => {
    scripted.script.writeWorkspaceFile = async (): Promise<FileVersion> => {
      throw new DesktopBridgeError({ code: 'file_too_large', message: 'Too large.' })
    }
    type({ text: 'const a = 2\n' })

    pressOnPanel({ key: 's' })

    await vi.waitFor(() => expect(bannerText()).toBe("This file is now larger than 1 MiB and can't be saved here."))
    expect(tabOf({ name: 'a.ts' }).querySelector('.file-tab__dirty')).not.toBeNull()
    expect(engine.readText({ documentId: A_ID })).toBe('const a = 2\n')
  })
})

describe('closing unsaved text (114 §6.10)', () => {
  it('asks Save / Discard / Cancel; Cancel keeps the tab and Discard closes it', () => {
    type({ text: 'const a = 2\n' })

    pressOnPanel({ key: 'w' })
    expect(bannerText()).toBe('Save your changes to a.ts?')
    clickBanner({ action: 'cancel' })
    expect(workspace.documents()).toHaveLength(2)
    tabOf({ name: 'a.ts' }).querySelector<HTMLElement>('.file-tab__close')?.click()
    clickBanner({ action: 'discard_then_close' })

    expect(workspace.documents().map((document) => document.name)).toEqual(['b.ts'])
    expect(scripted.script.workspaceFiles['src/a.ts']).toBe(LOADED_TEXT)
  })

  it('Save writes first and closes once saved', async () => {
    type({ text: 'const a = 2\n' })
    pressOnPanel({ key: 'w' })

    clickBanner({ action: 'save_then_close' })

    await vi.waitFor(() => expect(workspace.documents().map((document) => document.name)).toEqual(['b.ts']))
    expect(scripted.script.workspaceFiles['src/a.ts']).toBe('const a = 2\n')
  })

  it('closes a clean tab at once', () => {
    pressOnPanel({ key: 'w' })

    expect(workspace.documents().map((document) => document.name)).toEqual(['b.ts'])
  })
})

describe('a disconnected node (114 §6.10)', () => {
  it('keeps the text, notes the disconnection and does not save until it reconnects', async () => {
    type({ text: 'const a = 2\n' })
    isConnected = false
    panel.render()

    pressOnPanel({ key: 's' })

    expect(bannerText()).toBe('Disconnected from devbox. Your changes are kept; save when it reconnects.')
    expect(writes()).toEqual([])
    isConnected = true
    pressOnPanel({ key: 's' })
    await vi.waitFor(() => expect(scripted.script.workspaceFiles['src/a.ts']).toBe('const a = 2\n'))
  })
})
