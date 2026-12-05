// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { DesktopBridgeError, LOCAL_NODE_ID, type WorkspaceGitStatus } from '../src/shared/contract'
import { EditorPanel } from '../src/renderer/src/editor/editorPanel'
import { EditorWorkspace, GIT_STATUS_MAX_AGE_MS } from '../src/renderer/src/editor/editorWorkspace'
import { WorkspaceClient } from '../src/renderer/src/editor/workspaceClient'
import { FakeCodeEditorEngine } from './fixtures/fakeCodeEditorEngine'
import { createScriptedBridge, type ScriptedDesktopBridge } from './fixtures/scriptedDesktopBridge'

/**
 * 114.b.E: the worktree's git status in the panel: the header's path and branch, the explorer's change markers and
 * the Changes list, whose rows open the HEAD diff. The panel, the workspace and its documents run for real; the
 * scripted bridge stands in for the process boundary (its status compares `workspaceFiles` with `headFiles`).
 */

const SESSION_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f61'
const KEY: string = 'local:/work/slo'

let scripted: ScriptedDesktopBridge
let panel: EditorPanel
let workspace: EditorWorkspace
let engine: FakeCodeEditorEngine
let openedDiffs: string[]
let nowMs: number

beforeEach(async () => {
  scripted = createScriptedBridge({ sessions: [] })
  scripted.script.gitBranch = 'feat/grace-window'
  scripted.script.workspaceFiles = { 'src/a.ts': 'const a = 2\n', 'src/clean.ts': 'clean\n', 'notes.md': 'new\n' }
  scripted.script.headFiles = { 'src/a.ts': 'const a = 1\n', 'src/clean.ts': 'clean\n', 'src/gone.ts': 'gone\n' }
  openedDiffs = []
  nowMs = 1_000_000
  panel = new EditorPanel({
    onOpenFile: (): void => undefined,
    onOpenDiff: ({ path }: { readonly path: string }): void => void openedDiffs.push(path),
    viewportWidthPx: (): number => 1_000
  })
  document.body.append(panel.element)
  engine = new FakeCodeEditorEngine()
  await engine.start({ host: panel.surfaceHost() })
  const client: WorkspaceClient = new WorkspaceClient({ bridge: scripted.bridge, sessionId: SESSION_ID, nodeId: LOCAL_NODE_ID })
  workspace = new EditorWorkspace({
    key: KEY,
    worktreePath: '/work/slo',
    files: client,
    listing: client,
    history: client,
    gitStatus: client,
    engine,
    nodeLabel: 'devbox',
    now: (): number => nowMs,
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

function locationText(): string {
  return panel.element.querySelector('.editor-panel__location')?.textContent ?? ''
}

function changesTab(): HTMLButtonElement {
  const tab: HTMLButtonElement | null = panel.element.querySelector('[data-sidebar-view="changes"]')
  if (tab === null) throw new Error('No Changes tab')
  return tab
}

function explorerRow({ path }: { readonly path: string }): HTMLElement | null {
  return panel.element.querySelector<HTMLElement>(`.file-explorer__row[data-path="${path}"]`)
}

function changeRows(): { readonly path: string; readonly marker: string }[] {
  return [...panel.element.querySelectorAll<HTMLElement>('.changes-list__row')].map((row: HTMLElement) => ({
    path: row.dataset.path ?? '',
    marker: row.querySelector('.changes-list__marker')?.textContent ?? ''
  }))
}

async function expandSrc(): Promise<void> {
  await vi.waitFor(() => expect(explorerRow({ path: 'src' })).not.toBeNull())
  explorerRow({ path: 'src' })?.click()
  await vi.waitFor(() => expect(explorerRow({ path: 'src/a.ts' })).not.toBeNull())
}

describe('the worktree header (114.b.E)', () => {
  it('shows the worktree path and its branch', async () => {
    await workspace.refreshGitStatus()

    expect(locationText()).toBe('/work/slo · feat/grace-window')
  })

  it('names a detached HEAD, and shows the path alone for a worktree without git', async () => {
    scripted.script.gitBranch = null
    await workspace.refreshGitStatus()
    expect(locationText()).toBe('/work/slo')

    scripted.script.readWorkspaceGitStatus = async (): Promise<WorkspaceGitStatus> => ({ isRepository: true, branch: null, changes: [], truncated: false })
    await workspace.refreshGitStatus()
    expect(locationText()).toBe('/work/slo · detached HEAD')
  })
})

describe('copying the worktree path from the header (113.a.2.7 §6)', () => {
  function copyPathButtonOf(shownPanel: EditorPanel): HTMLButtonElement | null {
    return shownPanel.element.querySelector<HTMLButtonElement>('.editor-panel__head button[data-panel-action="copy-path"]')
  }

  it('offers no copy button when its owner gives the panel no clipboard', () => {
    expect(copyPathButtonOf(panel)).toBeNull()
  })

  it('shows Copy failed for 1.5 seconds when the clipboard refuses, then Copy path again', async () => {
    vi.useFakeTimers()
    const copiedPanel: EditorPanel = new EditorPanel({
      onOpenFile: (): void => undefined,
      copyText: async (): Promise<void> => {
        throw new Error('denied')
      },
      viewportWidthPx: (): number => 1_000
    })
    copiedPanel.showWorkspace({ workspace })

    copyPathButtonOf(copiedPanel)!.click()
    await vi.advanceTimersByTimeAsync(0)

    expect(copyPathButtonOf(copiedPanel)?.textContent).toBe('Copy failed')
    await vi.advanceTimersByTimeAsync(1_500)
    expect(copyPathButtonOf(copiedPanel)?.textContent).toBe('Copy path')
    vi.useRealTimers()
  })

  it('hides the copy button while the shown worktree has no path', () => {
    const copiedPanel: EditorPanel = new EditorPanel({ onOpenFile: (): void => undefined, copyText: async (): Promise<void> => undefined })
    const client: WorkspaceClient = new WorkspaceClient({ bridge: scripted.bridge, sessionId: SESSION_ID, nodeId: LOCAL_NODE_ID })
    const pathlessWorkspace: EditorWorkspace = new EditorWorkspace({
      key: KEY,
      files: client,
      listing: client,
      engine,
      nodeLabel: 'devbox',
      onDocumentsChanged: (): void => copiedPanel.render()
    })

    copiedPanel.showWorkspace({ workspace: pathlessWorkspace })

    expect(copyPathButtonOf(copiedPanel)?.hidden).toBe(true)
  })
})

describe('explorer change markers (114.b.E)', () => {
  it('marks modified and untracked files and leaves clean files alone', async () => {
    await workspace.refreshGitStatus()
    await expandSrc()

    expect(explorerRow({ path: 'src/a.ts' })?.dataset.change).toBe('modified')
    expect(explorerRow({ path: 'src/a.ts' })?.querySelector('.file-explorer__marker')?.textContent).toBe('M')
    expect(explorerRow({ path: 'notes.md' })?.querySelector('.file-explorer__marker')?.textContent).toBe('U')
    expect(explorerRow({ path: 'src/clean.ts' })?.dataset.change).toBeUndefined()
    expect(explorerRow({ path: 'src/clean.ts' })?.querySelector('.file-explorer__marker')).toBeNull()
  })

  it('moves the marker after a save makes the file equal to HEAD again', async () => {
    await workspace.refreshGitStatus()
    await expandSrc()
    await workspace.open({ path: 'src/a.ts' })
    engine.typeText({ documentId: `${KEY}:src/a.ts`, text: 'const a = 1\n' })

    await workspace.save({ documentId: `${KEY}:src/a.ts` })

    await vi.waitFor(() => expect(explorerRow({ path: 'src/a.ts' })?.dataset.change).toBeUndefined())
    expect(scripted.callsTo('readWorkspaceGitStatus')).toHaveLength(2)
  })
})

describe('the Changes list (114.b.E)', () => {
  it('lists every change with its letter and a count, and opens the diff of a clicked row', async () => {
    await workspace.refreshGitStatus()

    expect(changesTab().hidden).toBe(false)
    expect(changesTab().textContent).toBe('Changes 3')
    changesTab().click()
    expect(changeRows()).toEqual([
      { path: 'notes.md', marker: 'U' },
      { path: 'src/a.ts', marker: 'M' },
      { path: 'src/gone.ts', marker: 'D' }
    ])
    panel.element.querySelector<HTMLElement>('.changes-list__row[data-path="src/a.ts"]')?.click()

    expect(openedDiffs).toEqual(['src/a.ts'])
  })

  it('reads the status again when the Changes tab opens', async () => {
    await workspace.refreshGitStatus()
    scripted.script.workspaceFiles['src/clean.ts'] = 'edited\n'

    changesTab().click()

    await vi.waitFor(() => expect(changeRows().map((row) => row.path)).toContain('src/clean.ts'))
  })

  it('says so when nothing differs from HEAD', async () => {
    scripted.script.workspaceFiles = { 'src/a.ts': 'const a = 1\n', 'src/clean.ts': 'clean\n', 'src/gone.ts': 'gone\n' }
    await workspace.refreshGitStatus()

    changesTab().click()

    expect(changesTab().textContent).toBe('Changes')
    expect(panel.element.querySelector('.changes-list__note')?.textContent).toBe('No changes against HEAD.')
  })

  it('hides the Files and Changes switch for a worktree without git', async () => {
    scripted.script.gitBranch = null

    await workspace.refreshGitStatus()

    expect(panel.element.querySelector<HTMLElement>('.editor-panel__sidebar-tabs')?.hidden).toBe(true)
    expect(panel.element.querySelector<HTMLElement>('.file-explorer')?.closest<HTMLElement>('[hidden]')).toBeNull()
  })
})

describe('when the git status is read (114.b.E)', () => {
  it('keeps the last answer when a read fails', async () => {
    await workspace.refreshGitStatus()
    scripted.script.readWorkspaceGitStatus = async (): Promise<WorkspaceGitStatus> => {
      throw new DesktopBridgeError({ code: 'internal_error', message: 'Git did not answer in time.' })
    }

    await workspace.refreshGitStatus()

    expect(locationText()).toBe('/work/slo · feat/grace-window')
  })

  it('reads it from the disk poll only once the last answer is older than the maximum age', async () => {
    await workspace.refreshGitStatus()

    await workspace.checkDisk()
    expect(scripted.callsTo('readWorkspaceGitStatus')).toHaveLength(1)

    nowMs += GIT_STATUS_MAX_AGE_MS
    await workspace.checkDisk()
    expect(scripted.callsTo('readWorkspaceGitStatus')).toHaveLength(2)
  })

  it('queues one read behind a read in flight, shared by every refresh asked meanwhile', async () => {
    await Promise.all([workspace.refreshGitStatus(), workspace.refreshGitStatus(), workspace.refreshGitStatus()])

    expect(scripted.callsTo('readWorkspaceGitStatus')).toHaveLength(2)
  })

  it('sees a change made while an earlier read was in flight', async () => {
    let answerFirstRead: () => void = (): void => undefined
    const readDefault = scripted.script.readWorkspaceGitStatus
    scripted.script.readWorkspaceGitStatus = async (input): Promise<WorkspaceGitStatus> => {
      const status: WorkspaceGitStatus = await readDefault(input)
      scripted.script.readWorkspaceGitStatus = readDefault
      await new Promise<void>((resolve) => {
        answerFirstRead = resolve
      })
      return status
    }
    const firstRead: Promise<void> = workspace.refreshGitStatus()
    await vi.waitFor(() => expect(scripted.callsTo('readWorkspaceGitStatus')).toHaveLength(1))
    scripted.script.workspaceFiles['src/clean.ts'] = 'edited\n'

    const readAfterChange: Promise<void> = workspace.refreshGitStatus()
    answerFirstRead()
    await Promise.all([firstRead, readAfterChange])

    expect(workspace.gitStatus()?.changes.map((changedFile) => changedFile.path)).toContain('src/clean.ts')
  })
})
