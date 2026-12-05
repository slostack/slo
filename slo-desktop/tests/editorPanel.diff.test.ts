// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { LOCAL_NODE_ID } from '../src/shared/contract'
import type { OpenInEditorOutcome } from '../src/renderer/src/editor/editorIntent'
import { EditorPanel } from '../src/renderer/src/editor/editorPanel'
import { EditorWorkspace } from '../src/renderer/src/editor/editorWorkspace'
import { WorkspaceClient } from '../src/renderer/src/editor/workspaceClient'
import { FakeCodeEditorEngine } from './fixtures/fakeCodeEditorEngine'
import { createScriptedBridge, type ScriptedDesktopBridge } from './fixtures/scriptedDesktopBridge'

/**
 * 114.a.6 §6.7: the HEAD ↔ working tree diff, its Inline toggle, the fallbacks when HEAD has no text, and Compare on
 * the conflict banner. The panel, the workspace and its documents run for real; the scripted bridge stands in for
 * the process boundary and the jsdom engine for Monaco (its diff view is a `.fake-diff` element).
 */

const SESSION_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f61'
const KEY: string = 'local:/work/slo'
const A_ID: string = `${KEY}:src/a.ts`

let scripted: ScriptedDesktopBridge
let panel: EditorPanel
let workspace: EditorWorkspace
let engine: FakeCodeEditorEngine

beforeEach(async () => {
  scripted = createScriptedBridge({ sessions: [] })
  scripted.script.workspaceFiles = { 'src/a.ts': 'const a = 2\n', 'src/new.ts': 'new\n' }
  scripted.script.headFiles = { 'src/a.ts': 'const a = 1\n' }
  panel = new EditorPanel({
    onOpenFile: (): void => undefined,
    viewportWidthPx: (): number => 1_000,
    onCompare: ({ workspace: shown, documentId }): void => void shown.resolveConflict({ documentId, choice: 'compare' })
  })
  document.body.append(panel.element)
  engine = new FakeCodeEditorEngine()
  await engine.start({ host: panel.surfaceHost() })
  const client: WorkspaceClient = new WorkspaceClient({ bridge: scripted.bridge, sessionId: SESSION_ID, nodeId: LOCAL_NODE_ID })
  workspace = new EditorWorkspace({
    key: KEY,
    files: client,
    listing: client,
    history: client,
    engine,
    nodeLabel: 'devbox',
    onDocumentsChanged: (): void => panel.render()
  })
  engine.onDidChangeContent(({ documentId }) => workspace.contentChanged({ documentId }))
  panel.showWorkspace({ workspace })
  panel.open()
})

afterEach(() => {
  engine.dispose()
  document.body.replaceChildren()
})

function diffView(): HTMLElement | null {
  const view: HTMLElement | null = panel.element.querySelector<HTMLElement>('.fake-diff')
  return view === null || view.hidden ? null : view
}

function sideText({ side }: { readonly side: 'original' | 'modified' }): string {
  return diffView()?.querySelector(`[data-side="${side}"]`)?.textContent ?? ''
}

function diffBarText(): string {
  const bar: HTMLElement | null = panel.element.querySelector('.editor-panel__diffbar')
  return bar === null || bar.hidden ? '' : (bar.querySelector('.editor-panel__diffbar-title')?.textContent ?? '')
}

function clickDiffBar({ action }: { readonly action: string }): void {
  const button: HTMLButtonElement | null = panel.element.querySelector(`[data-diff-action="${action}"]`)
  if (button === null) throw new Error(`No diff bar button ${action}`)
  button.click()
}

function shownDocumentId(): string | null {
  return [...panel.element.querySelectorAll<HTMLElement>('pre[data-document-id]')].find((view) => !view.hidden)?.dataset.documentId ?? null
}

async function openDiff({ path }: { readonly path: string }): Promise<OpenInEditorOutcome> {
  const outcome: OpenInEditorOutcome = await workspace.showDiffAgainstHead({ path })
  panel.render()
  return outcome
}

describe('HEAD ↔ working tree diff (114.a.6)', () => {
  it('asks for the working text and the HEAD text and shows them side by side', async () => {
    const outcome: OpenInEditorOutcome = await openDiff({ path: './src/a.ts' })

    expect(outcome).toEqual({ kind: 'opened' })
    expect(scripted.callsTo('readWorkspaceHeadText').map((call) => call.input)).toEqual([{ sessionId: SESSION_ID, nodeId: LOCAL_NODE_ID, path: './src/a.ts' }])
    expect(sideText({ side: 'original' })).toBe('const a = 1\n')
    expect(sideText({ side: 'modified' })).toBe('const a = 2\n')
    expect(diffView()?.dataset).toMatchObject({ layout: 'side_by_side', originalLabel: 'HEAD', modifiedLabel: 'Working tree', languageName: 'typescript' })
    expect(diffBarText()).toBe('src/a.ts: HEAD ↔ Working tree')
  })

  it('shows an empty left side titled "Not in HEAD" for a file HEAD does not have', async () => {
    await openDiff({ path: 'src/new.ts' })

    expect(sideText({ side: 'original' })).toBe('')
    expect(diffView()?.dataset.originalLabel).toBe('Not in HEAD')
    expect(sideText({ side: 'modified' })).toBe('new\n')
  })

  it('opens the file only, with a note, when the worktree has no git repository', async () => {
    scripted.script.readWorkspaceHeadText = async ({ path }) => ({ path, existsInHead: false, text: null, isBinary: false, reason: 'not_a_repository' })

    const outcome: OpenInEditorOutcome = await openDiff({ path: 'src/a.ts' })

    expect(outcome).toEqual({ kind: 'opened', note: 'No git repository here; showing the file only.' })
    expect(diffView()).toBeNull()
    expect(shownDocumentId()).toBe(A_ID)
  })

  it('opens the file only, with a note, when the HEAD version is over 1 MiB', async () => {
    scripted.script.readWorkspaceHeadText = async ({ path }) => ({ path, existsInHead: true, text: null, isBinary: false, reason: 'over_limit' })

    const outcome: OpenInEditorOutcome = await openDiff({ path: 'src/a.ts' })

    expect(outcome).toEqual({ kind: 'opened', note: 'HEAD version is larger than 1 MiB; showing the file only.' })
    expect(shownDocumentId()).toBe(A_ID)
  })

  it('switches between side by side and inline, and back to the file when closed', async () => {
    await workspace.open({ path: 'src/a.ts' })
    await openDiff({ path: 'src/a.ts' })

    clickDiffBar({ action: 'layout' })
    expect(diffView()?.dataset.layout).toBe('inline')
    clickDiffBar({ action: 'layout' })
    expect(diffView()?.dataset.layout).toBe('side_by_side')

    clickDiffBar({ action: 'close' })
    expect(diffView()).toBeNull()
    expect(diffBarText()).toBe('')
    expect(shownDocumentId()).toBe(A_ID)
  })

  it('shows the unsaved buffer of a file already open in a tab, not the disk text', async () => {
    await workspace.open({ path: 'src/a.ts' })
    engine.typeText({ documentId: A_ID, text: 'const a = 3\n' })

    await openDiff({ path: 'src/a.ts' })

    expect(sideText({ side: 'modified' })).toBe('const a = 3\n')
  })

  it('returns to the file when its tab is clicked', async () => {
    await workspace.open({ path: 'src/a.ts' })
    await openDiff({ path: 'src/a.ts' })

    panel.element.querySelector<HTMLElement>('.file-tab')?.click()

    expect(diffView()).toBeNull()
    expect(shownDocumentId()).toBe(A_ID)
  })
})

describe('Compare on the conflict banner (114.a.6 S6-7)', () => {
  it('shows the disk text beside the buffer and keeps the banner', async () => {
    await workspace.open({ path: 'src/a.ts' })
    engine.typeText({ documentId: A_ID, text: 'const mine = 1\n' })
    scripted.script.workspaceFiles['src/a.ts'] = 'const agent = 1\n'
    await workspace.checkDisk()
    panel.render()

    panel.element.querySelector<HTMLButtonElement>('[data-banner-action="compare"]')?.click()

    await vi.waitFor(() => expect(diffView()).not.toBeNull())
    expect(sideText({ side: 'original' })).toBe('const agent = 1\n')
    expect(sideText({ side: 'modified' })).toBe('const mine = 1\n')
    expect(diffView()?.dataset).toMatchObject({ originalLabel: 'On disk', modifiedLabel: 'Your changes' })
    expect(panel.element.querySelector('.editor-panel__banner')?.getAttribute('data-banner-kind')).toBe('conflict')
  })

  it('closes the comparison when the conflict is reloaded', async () => {
    await workspace.open({ path: 'src/a.ts' })
    engine.typeText({ documentId: A_ID, text: 'const mine = 1\n' })
    scripted.script.workspaceFiles['src/a.ts'] = 'const agent = 1\n'
    await workspace.checkDisk()
    await workspace.resolveConflict({ documentId: A_ID, choice: 'compare' })

    await workspace.resolveConflict({ documentId: A_ID, choice: 'reload' })
    panel.render()

    expect(diffView()).toBeNull()
    expect(shownDocumentId()).toBe(A_ID)
  })
})
