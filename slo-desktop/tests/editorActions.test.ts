// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest'
import { registerEditorActions } from '../src/renderer/src/chat/actions/editorActions'
import { ChatActionRegistry } from '../src/renderer/src/chat/chatActionRegistry'
import { EditContextBook } from '../src/renderer/src/chat/editContextBook'
import type { OpenInEditorOutcome, OpenInEditorRequest } from '../src/renderer/src/editor/editorIntent'

/**
 * 114.a.6 §2.5, §6.7: every "open in editor" button in the chat goes through one registered action, and an edit row's
 * "Show context" reads the file once. The registry and the context book run for real; the editor and the file read
 * are the app's (`EditorWiring`), passed in as functions, so each is a recording function here.
 */

interface Harness {
  readonly root: HTMLElement
  readonly registry: ChatActionRegistry
  readonly requests: OpenInEditorRequest[]
  readonly notices: string[]
  readonly book: EditContextBook
  readonly contextChanges: { count: number }
}

function buildHarness({
  outcome = { kind: 'opened' },
  readFileText = async (): Promise<string> => ''
}: {
  readonly outcome?: OpenInEditorOutcome
  readonly readFileText?: (input: { readonly path: string }) => Promise<string>
} = {}): Harness {
  const root: HTMLElement = document.createElement('div')
  const registry: ChatActionRegistry = new ChatActionRegistry()
  const requests: OpenInEditorRequest[] = []
  const notices: string[] = []
  const book: EditContextBook = new EditContextBook()
  const contextChanges = { count: 0 }
  registerEditorActions({
    registry,
    editor: {
      openInEditor: async (request: OpenInEditorRequest): Promise<OpenInEditorOutcome> => {
        requests.push(request)
        return outcome
      },
      showNotice: ({ message }: { readonly message: string }): void => void notices.push(message),
      readFileText
    },
    editContexts: book,
    onEditContextChanged: (): void => void (contextChanges.count += 1)
  })
  root.addEventListener('click', (event: MouseEvent): void => void registry.dispatch({ event }))
  document.body.append(root)
  return { root, registry, requests, notices, book, contextChanges }
}

function click({ root, html }: { readonly root: HTMLElement; readonly html: string }): MouseEvent {
  root.innerHTML = html
  const event: MouseEvent = new MouseEvent('click', { bubbles: true, cancelable: true })
  root.querySelector('button')?.dispatchEvent(event)
  return event
}

describe('open-in-editor (114.a.6)', () => {
  it('reads data-path, data-line and data-mode and asks the editor; the session is the app\'s to bind', async () => {
    const { root, requests } = buildHarness()

    const event: MouseEvent = click({ root, html: '<summary><button data-action="open-in-editor" data-path="src/a.ts" data-line="40" data-mode="file">Open</button></summary>' })

    await vi.waitFor(() => expect(requests).toEqual([{ path: 'src/a.ts', line: 40, mode: 'file' }]))
    // Inside a tool row's <summary> the click must not also fold the row.
    expect(event.defaultPrevented).toBe(true)
  })

  it('asks for the diff without a line when the button names none', async () => {
    const { root, requests } = buildHarness()

    click({ root, html: '<button data-action="open-in-editor" data-path="src/a.ts" data-mode="diff">Open diff</button>' })

    await vi.waitFor(() => expect(requests).toEqual([{ path: 'src/a.ts', mode: 'diff' }]))
  })

  it('shows a refusal as a notice, and says nothing when the file opened', async () => {
    const refused = buildHarness({ outcome: { kind: 'refused', code: 'path_outside_worktree', message: "This path is outside the session's worktree." } })
    const opened = buildHarness()

    click({ root: refused.root, html: '<button data-action="open-in-editor" data-path="/etc/hosts.ts" data-mode="file">Open</button>' })
    click({ root: opened.root, html: '<button data-action="open-in-editor" data-path="src/a.ts" data-mode="file">Open</button>' })

    await vi.waitFor(() => expect(refused.notices).toEqual(["This path is outside the session's worktree."]))
    await vi.waitFor(() => expect(opened.requests).toHaveLength(1))
    expect(opened.notices).toEqual([])
  })

  it('shows the note of a diff that fell back to the file', async () => {
    const { root, notices } = buildHarness({ outcome: { kind: 'opened', note: 'No git repository here; showing the file only.' } })

    click({ root, html: '<button data-action="open-in-editor" data-path="src/a.ts" data-mode="diff">Open diff</button>' })

    await vi.waitFor(() => expect(notices).toEqual(['No git repository here; showing the file only.']))
  })
})

describe('show-edit-context (114.a.6 S6-6)', () => {
  const change = { operation: 'edit' as const, path: 'src/a.ts', edits: [{ oldText: 'two', newText: 'TWO' }] }

  it('reads the file once, locates the edit and asks for a redraw', async () => {
    const reads: string[] = []
    const { root, book, contextChanges } = buildHarness({
      readFileText: async ({ path }): Promise<string> => {
        reads.push(path)
        return 'one\nTWO\nthree\n'
      }
    })
    book.track({ key: 'call-1', change })

    click({ root, html: '<button data-action="show-edit-context" data-edit-key="call-1">Show context</button>' })

    await vi.waitFor(() => expect(contextChanges.count).toBe(1))
    expect(reads).toEqual(['src/a.ts'])
    expect(book.contextOf({ key: 'call-1' })).toEqual({ kind: 'located', oldText: 'one\ntwo\nthree\n', newText: 'one\nTWO\nthree\n' })
  })

  it('marks the context unavailable when the file changed since the edit, or cannot be read', async () => {
    const changed = buildHarness({ readFileText: async (): Promise<string> => 'one\nthree\n' })
    const unreadable = buildHarness({
      readFileText: async (): Promise<string> => {
        throw new Error('File not found: src/a.ts')
      }
    })
    changed.book.track({ key: 'call-1', change })
    unreadable.book.track({ key: 'call-1', change })

    click({ root: changed.root, html: '<button data-action="show-edit-context" data-edit-key="call-1">Show context</button>' })
    click({ root: unreadable.root, html: '<button data-action="show-edit-context" data-edit-key="call-1">Show context</button>' })

    await vi.waitFor(() => expect(changed.book.contextOf({ key: 'call-1' })).toEqual({ kind: 'unavailable' }))
    await vi.waitFor(() => expect(unreadable.book.contextOf({ key: 'call-1' })).toEqual({ kind: 'unavailable' }))
  })
})
