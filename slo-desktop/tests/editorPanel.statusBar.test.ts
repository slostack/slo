// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { LOCAL_NODE_ID, type WorkspaceFile } from '../src/shared/contract'
import { EditorPanel } from '../src/renderer/src/editor/editorPanel'
import { EditorWorkspace } from '../src/renderer/src/editor/editorWorkspace'
import { WorkspaceClient } from '../src/renderer/src/editor/workspaceClient'
import { FakeCodeEditorEngine } from './fixtures/fakeCodeEditorEngine'
import { createScriptedBridge, type ScriptedDesktopBridge } from './fixtures/scriptedDesktopBridge'

/**
 * 114.b.E, design §4: the status bar under the editor names where the caret is, how the file indents, its encoding,
 * line endings and language, the node, and whether ⌘S saves. The panel and workspace run for real; the caret comes
 * from the jsdom engine (Monaco reports it the same way, proven by the CSP smoke).
 */

const SESSION_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f61'
const KEY: string = 'local:/work/slo'
const TS_ID: string = `${KEY}:src/a.ts`

let scripted: ScriptedDesktopBridge
let panel: EditorPanel
let workspace: EditorWorkspace
let engine: FakeCodeEditorEngine

beforeEach(async () => {
  scripted = createScriptedBridge({ sessions: [] })
  scripted.script.workspaceFiles = { 'src/a.ts': 'function a() {\n  return 1\n}\n', Makefile: 'all:\n\techo\n' }
  panel = new EditorPanel({ onOpenFile: (): void => undefined, viewportWidthPx: (): number => 1_000 })
  document.body.append(panel.element)
  engine = new FakeCodeEditorEngine()
  await engine.start({ host: panel.surfaceHost() })
  engine.onDidMoveCaret((caret) => panel.showCaret({ caret }))
  const client: WorkspaceClient = new WorkspaceClient({ bridge: scripted.bridge, sessionId: SESSION_ID, nodeId: LOCAL_NODE_ID })
  workspace = new EditorWorkspace({ key: KEY, files: client, listing: client, engine, nodeLabel: 'devbox-sg1', onDocumentsChanged: (): void => panel.render() })
  panel.showWorkspace({ workspace })
  panel.open()
})

afterEach(() => {
  engine.dispose()
  document.body.replaceChildren()
})

function statusItems(): string[] {
  const bar: HTMLElement | null = panel.element.querySelector('.editor-status-bar')
  if (bar === null || bar.hidden) return []
  return [...bar.querySelectorAll<HTMLElement>('.editor-status-bar__item')].map((item: HTMLElement) => item.textContent ?? '')
}

async function openShown({ path, line }: { readonly path: string; readonly line?: number }): Promise<void> {
  await workspace.open({ path, line })
  panel.render()
}

describe('the editor status bar (114.b.E)', () => {
  it('is hidden while no file is open', () => {
    expect(statusItems()).toEqual([])
  })

  it('shows the design items for an editable TypeScript file', async () => {
    await openShown({ path: 'src/a.ts', line: 2 })

    expect(statusItems()).toEqual(['Ln 2, Col 1', 'Spaces: 2', 'UTF-8', 'LF', 'TypeScript', 'devbox-sg1 · ⌘S save'])
  })

  it('follows the caret', async () => {
    await openShown({ path: 'src/a.ts' })

    engine.moveCaret({ documentId: TS_ID, line: 3, column: 2 })

    expect(statusItems()[0]).toBe('Ln 3, Col 2')
  })

  it('names tab indentation, CRLF line endings and plain text', async () => {
    scripted.script.readWorkspaceFile = async ({ path }): Promise<WorkspaceFile> => ({
      path,
      text: 'all:\r\n\techo\r\n',
      version: { mtimeNs: '1', sizeBytes: 12, sha256: 'a'.repeat(64) },
      totalBytes: 12,
      isEditable: true,
      readOnlyReason: null,
      lineEnding: 'crlf'
    })

    await openShown({ path: 'notes' })

    expect(statusItems()).toEqual(['Ln 1, Col 1', 'Tab Size: 4', 'UTF-8', 'CRLF', 'Plain Text', 'devbox-sg1 · ⌘S save'])
  })

  it('says read-only and names the encoding of a binary file', async () => {
    scripted.script.readWorkspaceFile = async ({ path }): Promise<WorkspaceFile> => ({
      path,
      text: '',
      version: { mtimeNs: '1', sizeBytes: 4, sha256: 'b'.repeat(64) },
      totalBytes: 4,
      isEditable: false,
      readOnlyReason: 'binary',
      lineEnding: 'none'
    })

    await openShown({ path: 'logo.png' })

    expect(statusItems()).toEqual(['Ln 1, Col 1', 'Spaces: 4', 'Binary', 'Plain Text', 'devbox-sg1 · Read-only'])
  })

  it('shows the active file after switching tabs', async () => {
    await openShown({ path: 'src/a.ts', line: 3 })
    await openShown({ path: 'Makefile' })

    expect(statusItems()[0]).toBe('Ln 1, Col 1')
    expect(statusItems()).toContain('Tab Size: 4')
  })
})
