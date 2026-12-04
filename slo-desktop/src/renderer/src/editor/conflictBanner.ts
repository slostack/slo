import { buildElement } from '../dom/buildElement'
import { describeReadOnlyReason } from './editorIntent'
import type { OpenDocument } from './editorWorkspace'

/** A button of the banner. Each names what the user chose; the panel carries it out. */
export type BannerAction =
  | 'compare'
  | 'overwrite'
  | 'reload'
  | 'confirm_discard'
  | 'keep_buffer'
  | 'close'
  | 'save_then_close'
  | 'discard_then_close'
  | 'cancel'

/** A question the panel is asking about one document before it acts. */
export type BannerPrompt = 'discard_on_reload' | 'unsaved_on_close'

export interface ConflictBannerOptions {
  readonly onAction: (input: { readonly action: BannerAction; readonly documentId: string }) => void
  /** Shows Compare on the conflict banner. Off until 114.a.6 brings the diff view (114 §6.6). */
  readonly showsCompare?: boolean
}

/** What the banner says, with its buttons; null hides it. `kind` names the message for styles and tests. */
interface BannerContent {
  readonly kind: string
  readonly text: string
  readonly buttons: readonly { readonly action: BannerAction; readonly label: string; readonly isDisabled?: boolean }[]
}

/**
 * The one-line banner over the active file (114 §6.6, §6.10, 114.a.5 §8.9). Its main job is the conflict: the disk
 * changed under unsaved text, offering Compare (from 114.a.6), Overwrite and Reload. It also shows, in this order of
 * precedence: a pending question (discard before Reload; Save/Discard/Cancel before closing unsaved text), the
 * deleted-file banner, the disconnected-node note, a failed save, and the read-only reason.
 *
 * It only draws; every button is reported through `onAction` and the panel decides.
 */
export class ConflictBanner {
  readonly element: HTMLElement = buildElement({ tagName: 'div', className: 'editor-panel__banner', attributes: { role: 'status' } })
  private readonly options: ConflictBannerOptions
  private shownDocumentId: string | null = null

  constructor(options: ConflictBannerOptions) {
    this.options = options
    this.element.hidden = true
    this.element.addEventListener('click', (event: MouseEvent): void => {
      const button: HTMLElement | null = event.target instanceof Element ? event.target.closest<HTMLElement>('[data-banner-action]') : null
      if (button === null || this.shownDocumentId === null) return
      this.options.onAction({ action: button.dataset.bannerAction as BannerAction, documentId: this.shownDocumentId })
    })
  }

  /** Draws the banner for the active document (or hides it). */
  render({
    document,
    prompt,
    isConnected,
    nodeLabel
  }: {
    readonly document: OpenDocument | null
    readonly prompt: BannerPrompt | null
    readonly isConnected: boolean
    readonly nodeLabel: string
  }): void {
    const content: BannerContent | null = document === null ? null : this.contentFor({ document, prompt, isConnected, nodeLabel })
    this.shownDocumentId = document?.documentId ?? null
    this.element.hidden = content === null
    this.element.dataset.bannerKind = content?.kind ?? ''
    this.element.replaceChildren(
      ...(content === null
        ? []
        : [
            buildElement({ tagName: 'span', className: 'editor-panel__banner-text', text: content.text }),
            ...content.buttons.map(({ action, label, isDisabled = false }) =>
              buildElement({
                tagName: 'button',
                className: 'editor-panel__banner-action',
                text: label,
                attributes: { type: 'button', 'data-banner-action': action, ...(isDisabled ? { disabled: '' } : {}) }
              })
            )
          ])
    )
  }

  private contentFor({
    document,
    prompt,
    isConnected,
    nodeLabel
  }: {
    readonly document: OpenDocument
    readonly prompt: BannerPrompt | null
    readonly isConnected: boolean
    readonly nodeLabel: string
  }): BannerContent | null {
    const { name, status } = document
    if (prompt === 'unsaved_on_close') {
      return {
        kind: 'unsaved-on-close',
        text: `Save your changes to ${name}?`,
        buttons: [
          { action: 'save_then_close', label: 'Save', isDisabled: !isConnected },
          { action: 'discard_then_close', label: 'Discard' },
          { action: 'cancel', label: 'Cancel' }
        ]
      }
    }
    if (prompt === 'discard_on_reload') {
      return {
        kind: 'discard-on-reload',
        text: `Discard your changes to ${name}?`,
        buttons: [
          { action: 'confirm_discard', label: 'Discard' },
          { action: 'cancel', label: 'Cancel' }
        ]
      }
    }
    if (status.kind === 'conflict' && status.diskVersion === 'deleted') {
      return {
        kind: 'deleted',
        text: `${name} was deleted on disk.`,
        buttons: [
          { action: 'keep_buffer', label: 'Keep buffer' },
          { action: 'close', label: 'Close' }
        ]
      }
    }
    if (status.kind === 'conflict') {
      return {
        kind: 'conflict',
        text: `${name} changed on disk (the agent may have edited it after you opened it).`,
        buttons: [
          ...(this.options.showsCompare === true ? [{ action: 'compare' as const, label: 'Compare' }] : []),
          { action: 'overwrite', label: 'Overwrite', isDisabled: !isConnected },
          { action: 'reload', label: 'Reload' }
        ]
      }
    }
    if (!isConnected && document.hasUnsavedChanges) {
      return { kind: 'disconnected', text: `Disconnected from ${nodeLabel}. Your changes are kept; save when it reconnects.`, buttons: [] }
    }
    if (status.kind === 'failed') return { kind: 'failed', text: status.message, buttons: [] }
    if (document.readOnlyReason !== null) return { kind: 'read-only', text: describeReadOnlyReason({ reason: document.readOnlyReason }), buttons: [] }
    return null
  }
}
