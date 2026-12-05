// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { LOCAL_NODE_ID, type WorkspaceFile } from '../src/shared/contract'
import { EditorPanel, EDITOR_WIDTH_STORAGE_KEY } from '../src/renderer/src/editor/editorPanel'
import { EditorWorkspace } from '../src/renderer/src/editor/editorWorkspace'
import { WorkspaceClient } from '../src/renderer/src/editor/workspaceClient'
import { FakeCodeEditorEngine } from './fixtures/fakeCodeEditorEngine'
import { createScriptedBridge, type ScriptedDesktopBridge } from './fixtures/scriptedDesktopBridge'

/** 114.a.4 §6.5.1: the panel's tabs, keys, resize, maximise and close. */

const SESSION_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f61'
const VIEWPORT_WIDTH_PX: number = 1_000

let scripted: ScriptedDesktopBridge
let panel: EditorPanel
let workspace: EditorWorkspace
let engine: FakeCodeEditorEngine
let openedFromPanel: string[]

beforeEach(async () => {
  window.localStorage.clear()
  scripted = createScriptedBridge({ sessions: [] })
  scripted.script.workspaceFiles = { 'src/a.ts': 'a\n', 'src/b.ts': 'b\n' }
  openedFromPanel = []
  panel = new EditorPanel({
    onOpenFile: ({ path }: { readonly path: string }): void => void openedFromPanel.push(path),
    viewportWidthPx: (): number => VIEWPORT_WIDTH_PX
  })
  document.body.append(panel.element)
  engine = new FakeCodeEditorEngine()
  await engine.start({ host: panel.surfaceHost() })
  const client: WorkspaceClient = new WorkspaceClient({ bridge: scripted.bridge, sessionId: SESSION_ID, nodeId: LOCAL_NODE_ID })
  workspace = new EditorWorkspace({ key: 'local:/work/slo', files: client, listing: client, engine, nodeLabel: 'Local' })
  await workspace.open({ path: 'src/a.ts' })
  await workspace.open({ path: 'src/b.ts' })
  panel.showWorkspace({ workspace })
  panel.open()
})

afterEach(() => {
  engine.dispose()
  document.body.replaceChildren()
})

function tabLabels(): string[] {
  return [...panel.element.querySelectorAll<HTMLElement>('.file-tab__name')].map((tab: HTMLElement) => tab.textContent ?? '')
}

function pressOnPanel({ key }: { readonly key: string }): KeyboardEvent {
  const event: KeyboardEvent = new KeyboardEvent('keydown', { key, metaKey: true, bubbles: true, cancelable: true })
  panel.element.querySelector('.file-tabs')?.dispatchEvent(event)
  return event
}

function dragResizer({ toClientX }: { readonly toClientX: number }): void {
  const resizer: HTMLElement | null = panel.element.querySelector('.editor-panel__resizer')
  resizer?.dispatchEvent(new MouseEvent('pointerdown', { clientX: 600, bubbles: true }))
  window.dispatchEvent(new MouseEvent('pointermove', { clientX: toClientX }))
  window.dispatchEvent(new MouseEvent('pointerup', { clientX: toClientX }))
}

describe('EditorPanel', () => {
  it('shows one tab per open file with the active one marked', () => {
    expect(tabLabels()).toEqual(['a.ts', 'b.ts'])
    expect(panel.element.querySelector('.file-tab--active .file-tab__name')?.textContent).toBe('b.ts')
  })

  it('activates a tab on click and closes one with its close button', () => {
    panel.element.querySelector<HTMLElement>('[data-document-id="local:/work/slo:src/a.ts"]')?.click()
    expect(workspace.activeDocumentId()).toBe('local:/work/slo:src/a.ts')

    panel.element.querySelector<HTMLElement>('[data-document-id="local:/work/slo:src/a.ts"] .file-tab__close')?.click()
    expect(tabLabels()).toEqual(['b.ts'])
  })

  it('closes the active tab on ⌘W, and only inside the panel', () => {
    const event: KeyboardEvent = pressOnPanel({ key: 'w' })

    expect(tabLabels()).toEqual(['a.ts'])
    expect(event.defaultPrevented).toBe(true)
  })

  it('opens quick open on ⌘P and passes the chosen file to the app', async () => {
    pressOnPanel({ key: 'p' })
    await settleBridgeAnswers()

    const field: HTMLInputElement | null = panel.element.querySelector('.quick-open input')
    field?.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }))

    expect(openedFromPanel).toEqual(['src/a.ts'])
  })

  it('shows the read-only reason of the active file in a banner', async () => {
    scripted.script.readWorkspaceFile = async (): Promise<WorkspaceFile> => ({
      path: 'logo.png',
      text: '',
      version: { mtimeNs: '1', sizeBytes: 9, sha256: '0'.repeat(64) },
      totalBytes: 9,
      isEditable: false,
      readOnlyReason: 'binary',
      lineEnding: 'none'
    })
    await workspace.open({ path: 'logo.png' })

    panel.render()

    const banner: HTMLElement | null = panel.element.querySelector('.editor-panel__banner')
    expect(banner?.hidden).toBe(false)
    expect(banner?.textContent).toBe('Binary file.')
  })

  it('clamps a drag to between 320 px and 70 % of the window and remembers the width', () => {
    dragResizer({ toClientX: VIEWPORT_WIDTH_PX - 100 })
    expect(panel.element.style.getPropertyValue('--editor-w')).toBe('320px')

    dragResizer({ toClientX: 0 })
    expect(panel.element.style.getPropertyValue('--editor-w')).toBe('700px')
    expect(window.localStorage.getItem(EDITOR_WIDTH_STORAGE_KEY)).toBe('700')
  })

  it('maximises and restores, and hides on close', () => {
    panel.element.querySelector<HTMLElement>('[data-panel-action="maximise"]')?.click()
    expect(panel.element.classList.contains('editor-panel--maximised')).toBe(true)

    panel.element.querySelector<HTMLElement>('[data-panel-action="maximise"]')?.click()
    expect(panel.element.classList.contains('editor-panel--maximised')).toBe(false)

    panel.element.querySelector<HTMLElement>('[data-panel-action="close"]')?.click()
    expect(panel.isOpen()).toBe(false)
  })
})

/** Quick open loads the index asynchronously; one macrotask lets the scripted bridge answer. */
async function settleBridgeAnswers(): Promise<void> {
  await new Promise((resolve) => setTimeout(resolve, 0))
}
