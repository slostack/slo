// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { DesktopBridgeError, LOCAL_NODE_ID, type WorkspaceFile } from '../src/shared/contract'
import { EditorWorkspace } from '../src/renderer/src/editor/editorWorkspace'
import { WorkspaceClient } from '../src/renderer/src/editor/workspaceClient'
import { FakeCodeEditorEngine } from './fixtures/fakeCodeEditorEngine'
import { createScriptedBridge, type ScriptedDesktopBridge } from './fixtures/scriptedDesktopBridge'

/**
 * 114.a.4 §6.5.3: one EditorWorkspace per worktree owns the open files. It runs over the real WorkspaceClient
 * and the jsdom engine stand-in (Monaco cannot run in jsdom); the scripted bridge stands in for the process boundary.
 */

const SESSION_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f61'
const WORKSPACE_KEY: string = `${LOCAL_NODE_ID}:/work/slo`

let host: HTMLElement
let scripted: ScriptedDesktopBridge
let engine: FakeCodeEditorEngine

beforeEach(async () => {
  host = document.createElement('div')
  document.body.append(host)
  scripted = createScriptedBridge({ sessions: [] })
  scripted.script.workspaceFiles = {
    'src/app.ts': Array.from({ length: 60 }, (_unused: unknown, index: number) => `line ${index + 1}`).join('\n'),
    'src/auth/session.ts': 'export const session = 1\n'
  }
  engine = new FakeCodeEditorEngine()
  await engine.start({ host })
})

afterEach(() => {
  engine.dispose()
  host.remove()
})

function buildWorkspace({ now = (): number => 0 }: { readonly now?: () => number } = {}): EditorWorkspace {
  const client: WorkspaceClient = new WorkspaceClient({ bridge: scripted.bridge, sessionId: SESSION_ID, nodeId: LOCAL_NODE_ID })
  return new EditorWorkspace({ key: WORKSPACE_KEY, files: client, listing: client, engine, nodeLabel: 'Local', now })
}

function visibleDocumentText(): string | null {
  return host.querySelector<HTMLElement>('pre:not([hidden])')?.textContent ?? null
}

describe('EditorWorkspace (114.a.4 §6.5.3)', () => {
  it('opens a file as the active tab, editable (114.a.5), with the session confining the request', async () => {
    const workspace: EditorWorkspace = buildWorkspace()

    const outcome = await workspace.open({ path: 'src/auth/session.ts' })

    expect(outcome).toEqual({ kind: 'opened' })
    expect(workspace.documents().map((document) => document.path)).toEqual(['src/auth/session.ts'])
    expect(workspace.activeDocumentId()).toBe(`${WORKSPACE_KEY}:src/auth/session.ts`)
    expect(visibleDocumentText()).toBe('export const session = 1\n')
    expect(host.querySelector<HTMLElement>('pre:not([hidden])')?.dataset).toMatchObject({ languageName: 'typescript', readOnly: 'false' })
    expect(scripted.callsTo('readWorkspaceFile')[0].input).toEqual({ sessionId: SESSION_ID, nodeId: LOCAL_NODE_ID, path: 'src/auth/session.ts' })
  })

  it('reveals the requested line', async () => {
    const workspace: EditorWorkspace = buildWorkspace()

    await workspace.open({ path: 'src/app.ts', line: 40 })

    const shown: HTMLElement | null = host.querySelector<HTMLElement>('pre:not([hidden])')
    expect(shown?.dataset.revealedLine).toBe('40')
  })

  it('focuses the open tab when the same file is opened again under another spelling', async () => {
    const workspace: EditorWorkspace = buildWorkspace()
    await workspace.open({ path: 'src/app.ts' })
    await workspace.open({ path: 'src/auth/session.ts' })

    await workspace.open({ path: './src/app.ts' })
    await workspace.open({ path: '/work/slo/src/app.ts' })

    expect(workspace.documents()).toHaveLength(2)
    expect(workspace.activeDocumentId()).toBe(`${WORKSPACE_KEY}:src/app.ts`)
    expect(visibleDocumentText()).toContain('line 1\nline 2')
  })

  it('closes a tab and shows its neighbour', async () => {
    const workspace: EditorWorkspace = buildWorkspace()
    await workspace.open({ path: 'src/app.ts' })
    await workspace.open({ path: 'src/auth/session.ts' })

    workspace.close({ documentId: `${WORKSPACE_KEY}:src/auth/session.ts` })

    expect(workspace.documents().map((document) => document.path)).toEqual(['src/app.ts'])
    expect(workspace.activeDocumentId()).toBe(`${WORKSPACE_KEY}:src/app.ts`)
    expect(host.querySelectorAll('pre')).toHaveLength(1)
  })

  it('keeps the read-only reason of a file the helper marked', async () => {
    const big: WorkspaceFile = {
      path: 'dist/bundle.js',
      text: 'x',
      version: { mtimeNs: '1', sizeBytes: 2_000_000, sha256: '0'.repeat(64) },
      totalBytes: 2_000_000,
      isEditable: false,
      readOnlyReason: 'over_edit_limit',
      lineEnding: 'none'
    }
    scripted.script.readWorkspaceFile = async (): Promise<WorkspaceFile> => big
    const workspace: EditorWorkspace = buildWorkspace()

    await workspace.open({ path: 'dist/bundle.js' })

    expect(workspace.activeDocument()).toMatchObject({ readOnlyReason: 'over_edit_limit', isEditable: false })
    expect(host.querySelector<HTMLElement>('pre:not([hidden])')?.dataset.readOnly).toBe('true')
  })

  it('answers unsupported for a node whose helper is too old', async () => {
    scripted.script.readWorkspaceFile = async (): Promise<WorkspaceFile> => {
      throw new DesktopBridgeError({ code: 'workspace_unsupported', message: 'Too old.' })
    }

    const outcome = await buildWorkspace().open({ path: 'src/app.ts' })

    expect(outcome).toEqual({ kind: 'unsupported', message: 'The Slo on Local is too old for the editor. Update Slo there to use it.' })
  })

  it('answers refused with the user text for a path outside the worktree and a missing file', async () => {
    const workspace: EditorWorkspace = buildWorkspace()

    expect(await workspace.open({ path: '../secret.txt' })).toEqual({
      kind: 'refused',
      code: 'path_outside_worktree',
      message: "This path is outside the session's worktree."
    })
    expect(await workspace.open({ path: 'src/missing.ts' })).toEqual({
      kind: 'refused',
      code: 'file_not_found',
      message: 'File not found: src/missing.ts'
    })
    expect(workspace.documents()).toEqual([])
  })

  it('keeps the quick-open index for 30 seconds', async () => {
    let clockMs: number = 0
    const workspace: EditorWorkspace = buildWorkspace({ now: (): number => clockMs })

    await workspace.listFiles()
    clockMs = 29_000
    await workspace.listFiles()
    clockMs = 31_000
    await workspace.listFiles()

    expect(scripted.callsTo('listWorkspaceFiles')).toHaveLength(2)
  })
})
