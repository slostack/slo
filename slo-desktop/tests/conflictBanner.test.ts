// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'
import { ConflictBanner, type BannerAction, type BannerPrompt } from '../src/renderer/src/editor/conflictBanner'
import type { DocumentStatus } from '../src/renderer/src/editor/editorDocument'
import type { OpenDocument } from '../src/renderer/src/editor/editorWorkspace'

/** 114.a.5 §8.9: the banner's texts and buttons; every button reports its action for the active document. */

const DISK_VERSION = { mtimeNs: '2', sizeBytes: 3, sha256: 'b'.repeat(64) }

function documentWith({ status, hasUnsavedChanges = true }: { readonly status: DocumentStatus; readonly hasUnsavedChanges?: boolean }): OpenDocument {
  return {
    documentId: 'w:src/app.ts',
    path: 'src/app.ts',
    name: 'app.ts',
    version: { mtimeNs: '1', sizeBytes: 3, sha256: 'a'.repeat(64) },
    isEditable: true,
    readOnlyReason: null,
    status,
    hasUnsavedChanges
  }
}

function draw({
  document,
  prompt = null,
  isConnected = true,
  showsCompare = false
}: {
  readonly document: OpenDocument
  readonly prompt?: BannerPrompt | null
  readonly isConnected?: boolean
  readonly showsCompare?: boolean
}): { readonly banner: ConflictBanner; readonly actions: BannerAction[] } {
  const actions: BannerAction[] = []
  const banner = new ConflictBanner({ showsCompare, onAction: ({ action }) => void actions.push(action) })
  banner.render({ document, prompt, isConnected, nodeLabel: 'devbox' })
  return { banner, actions }
}

function buttonsOf(banner: ConflictBanner): string[] {
  return [...banner.element.querySelectorAll('button')].map((button: HTMLButtonElement) => `${button.textContent}${button.disabled ? ' (disabled)' : ''}`)
}

describe('ConflictBanner (114.a.5)', () => {
  it('names the file changed on disk and offers Overwrite and Reload, Compare only once 114.a.6 provides it', () => {
    const { banner, actions } = draw({ document: documentWith({ status: { kind: 'conflict', diskVersion: DISK_VERSION } }) })

    expect(banner.element.textContent).toContain('app.ts changed on disk (the agent may have edited it after you opened it).')
    expect(buttonsOf(banner)).toEqual(['Overwrite', 'Reload'])
    banner.element.querySelector<HTMLButtonElement>('[data-banner-action="overwrite"]')?.click()
    expect(actions).toEqual(['overwrite'])
    expect(buttonsOf(draw({ document: documentWith({ status: { kind: 'conflict', diskVersion: DISK_VERSION } }), showsCompare: true }).banner)).toEqual([
      'Compare',
      'Overwrite',
      'Reload'
    ])
  })

  it('offers Keep buffer and Close for a file deleted on disk', () => {
    const { banner } = draw({ document: documentWith({ status: { kind: 'conflict', diskVersion: 'deleted' } }) })

    expect(banner.element.textContent).toContain('app.ts was deleted on disk.')
    expect(buttonsOf(banner)).toEqual(['Keep buffer', 'Close'])
  })

  it('asks before a Reload discards unsaved text, and before closing it', () => {
    const conflict: OpenDocument = documentWith({ status: { kind: 'conflict', diskVersion: DISK_VERSION } })
    const discard = draw({ document: conflict, prompt: 'discard_on_reload' }).banner
    const close = draw({ document: documentWith({ status: { kind: 'dirty' } }), prompt: 'unsaved_on_close' }).banner

    expect(discard.element.textContent).toContain('Discard your changes to app.ts?')
    expect(buttonsOf(discard)).toEqual(['Discard', 'Cancel'])
    expect(close.element.textContent).toContain('Save your changes to app.ts?')
    expect(buttonsOf(close)).toEqual(['Save', 'Discard', 'Cancel'])
  })

  it('notes a disconnected node over unsaved text and disables what would write', () => {
    const dirty = draw({ document: documentWith({ status: { kind: 'dirty' } }), isConnected: false }).banner
    const conflict = draw({ document: documentWith({ status: { kind: 'conflict', diskVersion: DISK_VERSION } }), isConnected: false }).banner

    expect(dirty.element.textContent).toBe('Disconnected from devbox. Your changes are kept; save when it reconnects.')
    expect(buttonsOf(conflict)).toEqual(['Overwrite (disabled)', 'Reload'])
  })

  it('shows a failed save, and hides for a clean editable file', () => {
    const failed = draw({ document: documentWith({ status: { kind: 'failed', message: 'Could not save app.ts: disk full' } }) }).banner
    const clean = draw({ document: documentWith({ status: { kind: 'clean' }, hasUnsavedChanges: false }) }).banner

    expect(failed.element.textContent).toBe('Could not save app.ts: disk full')
    expect(clean.element.hidden).toBe(true)
  })
})
