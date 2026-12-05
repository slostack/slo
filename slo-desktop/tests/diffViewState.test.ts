import { describe, expect, it } from 'vitest'
import { diffFromToolChange } from '../src/renderer/src/markdown/diff/diffFromToolChange'
import { diffFromUnified } from '../src/renderer/src/markdown/diff/diffFromUnified'
import { DIFF_LAYOUT_STORAGE_KEY, DiffViewStateStore, type DiffLayoutStorage, type DiffViewState } from '../src/renderer/src/markdown/diff/diffViewState'
import type { DiffDocument } from '../src/renderer/src/markdown/diff/diffDocument'

/** 114 §4.4, D6: the layout a diff opens with is a global default in storage; a missing or broken storage means unified. */

class MemoryStorage implements DiffLayoutStorage {
  readonly valueByKey: Map<string, string> = new Map<string, string>()

  getItem(key: string): string | null {
    return this.valueByKey.get(key) ?? null
  }

  setItem(key: string, value: string): void {
    this.valueByKey.set(key, value)
  }
}

class BrokenStorage implements DiffLayoutStorage {
  getItem(): string | null {
    throw new Error('storage blocked')
  }

  setItem(): void {
    throw new Error('storage blocked')
  }
}

const FENCE_DOCUMENT: DiffDocument = diffFromUnified({ source: '-a\n+b', defaultLanguageName: null })

describe('DiffViewStateStore', () => {
  it('WHEN storage holds split THEN diffs open split', () => {
    const storage: MemoryStorage = new MemoryStorage()
    storage.setItem(DIFF_LAYOUT_STORAGE_KEY, 'split')

    expect(new DiffViewStateStore({ storage }).defaultLayout).toBe('split')
  })

  it('WHEN storage is empty, missing or throws THEN diffs open unified and a switch does not throw', () => {
    const broken: DiffViewStateStore = new DiffViewStateStore({ storage: new BrokenStorage() })

    expect(new DiffViewStateStore({ storage: new MemoryStorage() }).defaultLayout).toBe('unified')
    expect(new DiffViewStateStore({ storage: null }).defaultLayout).toBe('unified')
    expect(broken.defaultLayout).toBe('unified')
    expect(() => broken.setFileLayout({ diffKey: 'k', document: FENCE_DOCUMENT, fileKey: '0', layout: 'split' })).not.toThrow()
  })

  it('WHEN a file is switched THEN the default changes at once: a diff seen before keeps its layout and a diff first seen after opens in it', () => {
    const storage: MemoryStorage = new MemoryStorage()
    const store: DiffViewStateStore = new DiffViewStateStore({ storage })
    const seenBefore: DiffViewState = store.stateFor({ diffKey: 'seen', document: FENCE_DOCUMENT })

    store.setFileLayout({ diffKey: 'k', document: FENCE_DOCUMENT, fileKey: '0', layout: 'split' })

    expect(seenBefore.layout).toBe('unified')
    expect(store.stateFor({ diffKey: 'k', document: FENCE_DOCUMENT }).layoutByFileKey.get('0')).toBe('split')
    expect(store.stateFor({ diffKey: 'seen', document: FENCE_DOCUMENT }).layout).toBe('unified')
    expect(store.stateFor({ diffKey: 'new', document: FENCE_DOCUMENT }).layout).toBe('split')
    expect(store.defaultLayout).toBe('split')
    expect(new DiffViewStateStore({ storage }).defaultLayout).toBe('split')
  })

  it('WHEN a diff is untouched THEN a tool diff starts folded and a fence never folds', () => {
    const store: DiffViewStateStore = new DiffViewStateStore({ storage: null })
    const toolDocument: DiffDocument = diffFromToolChange({ change: { operation: 'write', path: 'a.txt', content: 'x' } })

    expect(store.stateFor({ diffKey: 'tool', document: toolDocument }).isFoldedAtLineLimit).toBe(true)
    expect(store.stateFor({ diffKey: 'fence', document: FENCE_DOCUMENT }).isFoldedAtLineLimit).toBe(false)
  })
})
