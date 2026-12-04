// @vitest-environment jsdom
import { afterEach, describe, expect, it } from 'vitest'
import type { WorkspaceDirectoryListing } from '../src/shared/contract'
import { FileExplorer } from '../src/renderer/src/editor/fileExplorer'

/** 114.a.4 §6.5.4: the explorer loads each folder lazily, once, and opens files on click. */

const LISTINGS: Readonly<Record<string, WorkspaceDirectoryListing>> = {
  '': {
    directory: '',
    entries: [
      { name: 'src', path: 'src', kind: 'directory', sizeBytes: null, isSymlink: false },
      { name: 'README.md', path: 'README.md', kind: 'file', sizeBytes: 10, isSymlink: false }
    ],
    truncated: false
  },
  src: {
    directory: 'src',
    entries: [
      { name: 'auth', path: 'src/auth', kind: 'directory', sizeBytes: null, isSymlink: false },
      { name: 'app.ts', path: 'src/app.ts', kind: 'file', sizeBytes: 3, isSymlink: false }
    ],
    truncated: true
  },
  'src/auth': {
    directory: 'src/auth',
    entries: [{ name: 'session.ts', path: 'src/auth/session.ts', kind: 'file', sizeBytes: 3, isSymlink: false }],
    truncated: false
  }
}

interface ExplorerUnderTest {
  readonly explorer: FileExplorer
  readonly listedDirectories: string[]
  readonly openedPaths: string[]
}

function mountExplorer(): ExplorerUnderTest {
  const listedDirectories: string[] = []
  const openedPaths: string[] = []
  const explorer: FileExplorer = new FileExplorer({
    listDirectory: async ({ directory }: { readonly directory: string }): Promise<WorkspaceDirectoryListing> => {
      listedDirectories.push(directory)
      return LISTINGS[directory]
    },
    onOpenFile: ({ path }: { readonly path: string }): void => void openedPaths.push(path),
    onRefresh: (): void => undefined
  })
  document.body.append(explorer.element)
  return { explorer, listedDirectories, openedPaths }
}

function rowFor({ explorer, path }: { readonly explorer: FileExplorer; readonly path: string }): HTMLButtonElement {
  const row: HTMLButtonElement | null = explorer.element.querySelector<HTMLButtonElement>(`[data-path="${path}"]`)
  if (row === null) throw new Error(`No explorer row for ${path}`)
  return row
}

afterEach(() => {
  document.body.replaceChildren()
})

describe('FileExplorer', () => {
  it('shows the root, and lists a folder only once however often it is expanded', async () => {
    const { explorer, listedDirectories } = mountExplorer()
    await explorer.load()

    await explorer.toggle({ path: 'src' })
    await explorer.toggle({ path: 'src' })
    await explorer.toggle({ path: 'src' })

    expect(listedDirectories).toEqual(['', 'src'])
    expect(rowFor({ explorer, path: 'src/app.ts' }).textContent).toContain('app.ts')
  })

  it('collapses an expanded folder on a second click', async () => {
    const { explorer } = mountExplorer()
    await explorer.load()
    await explorer.toggle({ path: 'src' })

    await explorer.toggle({ path: 'src' })

    expect(explorer.element.querySelector('[data-path="src/app.ts"]')).toBeNull()
  })

  it('opens a file when its row is clicked', async () => {
    const { explorer, openedPaths } = mountExplorer()
    await explorer.load()

    rowFor({ explorer, path: 'README.md' }).click()

    expect(openedPaths).toEqual(['README.md'])
  })

  it('notes a truncated folder', async () => {
    const { explorer } = mountExplorer()
    await explorer.load()
    await explorer.toggle({ path: 'src' })

    expect(explorer.element.textContent).toContain('Showing the first 2,000 entries.')
  })

  it('reveals a nested folder by expanding each folder on its way', async () => {
    const { explorer } = mountExplorer()
    await explorer.load()

    await explorer.revealDirectory({ path: 'src/auth' })

    expect(rowFor({ explorer, path: 'src/auth/session.ts' })).toBeTruthy()
    expect(rowFor({ explorer, path: 'src/auth' }).classList.contains('file-explorer__row--revealed')).toBe(true)
  })
})
