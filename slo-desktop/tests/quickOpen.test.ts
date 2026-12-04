// @vitest-environment jsdom
import { afterEach, describe, expect, it } from 'vitest'
import type { WorkspaceFileIndex } from '../src/shared/contract'
import { QuickOpen } from '../src/renderer/src/editor/quickOpen'

/** 114.a.4 §6.5.4: ⌘P quick open filters the worktree index and opens the chosen file. */

interface QuickOpenUnderTest {
  readonly quickOpen: QuickOpen
  readonly openedPaths: string[]
}

function mountQuickOpen({ index }: { readonly index: WorkspaceFileIndex }): QuickOpenUnderTest {
  const openedPaths: string[] = []
  const quickOpen: QuickOpen = new QuickOpen({
    listFiles: async (): Promise<WorkspaceFileIndex> => index,
    onOpenFile: ({ path }: { readonly path: string }): void => void openedPaths.push(path)
  })
  document.body.append(quickOpen.element)
  return { quickOpen, openedPaths }
}

function input(quickOpen: QuickOpen): HTMLInputElement {
  const field: HTMLInputElement | null = quickOpen.element.querySelector('input')
  if (field === null) throw new Error('quick open has no input')
  return field
}

function typeQuery({ quickOpen, query }: { readonly quickOpen: QuickOpen; readonly query: string }): void {
  input(quickOpen).value = query
  input(quickOpen).dispatchEvent(new Event('input'))
}

function press({ quickOpen, key }: { readonly quickOpen: QuickOpen; readonly key: string }): void {
  input(quickOpen).dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true }))
}

function resultPaths(quickOpen: QuickOpen): string[] {
  return [...quickOpen.element.querySelectorAll<HTMLElement>('[data-path]')].map((row: HTMLElement) => row.dataset.path ?? '')
}

afterEach(() => {
  document.body.replaceChildren()
})

describe('QuickOpen', () => {
  const index: WorkspaceFileIndex = { paths: ['README.md', 'src/app.ts', 'src/auth/session.ts'], truncated: false }

  it('opens over the panel with the input focused and every file listed', async () => {
    const { quickOpen } = mountQuickOpen({ index })

    await quickOpen.open()

    expect(quickOpen.element.hidden).toBe(false)
    expect(document.activeElement).toBe(input(quickOpen))
    expect(resultPaths(quickOpen)).toEqual(index.paths)
  })

  it('filters as the user types and opens the top match on Enter', async () => {
    const { quickOpen, openedPaths } = mountQuickOpen({ index })
    await quickOpen.open()

    typeQuery({ quickOpen, query: 'sess' })
    press({ quickOpen, key: 'Enter' })

    expect(openedPaths).toEqual(['src/auth/session.ts'])
    expect(quickOpen.element.hidden).toBe(true)
  })

  it('moves the choice with the arrow keys', async () => {
    const { quickOpen, openedPaths } = mountQuickOpen({ index })
    await quickOpen.open()

    press({ quickOpen, key: 'ArrowDown' })
    press({ quickOpen, key: 'Enter' })

    expect(openedPaths).toEqual(['src/app.ts'])
  })

  it('closes on Escape without opening anything', async () => {
    const { quickOpen, openedPaths } = mountQuickOpen({ index })
    await quickOpen.open()

    press({ quickOpen, key: 'Escape' })

    expect(quickOpen.element.hidden).toBe(true)
    expect(openedPaths).toEqual([])
  })

  it('notes a truncated index', async () => {
    const { quickOpen } = mountQuickOpen({ index: { paths: ['a.ts'], truncated: true } })

    await quickOpen.open()

    expect(quickOpen.element.textContent).toContain('Only part of this worktree is indexed.')
  })
})
