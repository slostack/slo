/**
 * Copy buttons (113.a.2.7 §6): every Copy button goes through the bridge's `copyText`, the only clipboard path. A chat
 * card shows the outcome on its own button until the chat renders again; a header button (the session id, the
 * worktree path in the chat and editor headers) shows it for {@link COPY_FEEDBACK_MS} through {@link TimedCopyFeedback}.
 */

/** Puts text on the system clipboard (the bridge's `copyText`). Rejects when it cannot. */
export type CopyText = (input: { readonly text: string }) => Promise<void>

export const COPIED_LABEL: string = 'Copied'
export const COPY_FAILED_LABEL: string = 'Copy failed'

/** What a Copy button shows after a click. */
export type CopyFeedback = typeof COPIED_LABEL | typeof COPY_FAILED_LABEL

/** How long a header Copy button keeps showing its outcome (113.a.2.7 §6). */
export const COPY_FEEDBACK_MS: number = 1_500

export interface CopyCardTextOptions {
  /** The clicked Copy button; it shows the outcome. */
  readonly button: HTMLElement
  /** The text to copy. Null when the card no longer has it, which counts as a failed copy. */
  readonly text: string | null
  readonly copyText: CopyText
}

/** Copy a card's text through the bridge and show the outcome on the card's button. */
export async function copyCardText({ button, text, copyText }: CopyCardTextOptions): Promise<void> {
  button.textContent = await copyThroughBridge({ text, copyText })
}

/**
 * Send text to the clipboard bridge.
 *
 * @returns {Promise<CopyFeedback>} `Copied`, or `Copy failed` when there is no text or the bridge refused.
 */
export async function copyThroughBridge({ text, copyText }: { readonly text: string | null; readonly copyText: CopyText }): Promise<CopyFeedback> {
  if (text === null) return COPY_FAILED_LABEL
  try {
    await copyText({ text })
    return COPIED_LABEL
  } catch {
    return COPY_FAILED_LABEL
  }
}

/** What a {@link TimedCopyFeedback} needs from the button's owner. */
export interface TimedCopyFeedbackOptions {
  readonly copyText: CopyText
  /** Called when the label to show changes: after a copy, and when the outcome expires. The owner redraws its button. */
  readonly onLabelChange: () => void
}

/**
 * The outcome of one header Copy button. It copies through the bridge, shows `Copied` or `Copy failed` for
 * {@link COPY_FEEDBACK_MS}, then the button's own label again. The outcome survives the owner's re-renders until it
 * expires or the owner {@link clear}s it. One per button; the owner keeps the button's markup.
 */
export class TimedCopyFeedback {
  private readonly options: TimedCopyFeedbackOptions
  /** The outcome shown now, or null while the button shows its own label. */
  private feedback: CopyFeedback | null = null
  private expiryTimerId: ReturnType<typeof setTimeout> | null = null

  constructor(options: TimedCopyFeedbackOptions) {
    this.options = options
  }

  /**
   * Copy the text and show the outcome until it expires.
   *
   * @param {object} input - What to copy.
   * @param {string | null} input.text - The text, or null when there is none, which shows as a failed copy.
   * @returns {Promise<void>} Resolves once the outcome shows. Never rejects: a refusal shows as `Copy failed`.
   */
  async copy({ text }: { readonly text: string | null }): Promise<void> {
    const feedback: CopyFeedback = await copyThroughBridge({ text, copyText: this.options.copyText })
    this.clear()
    this.feedback = feedback
    this.expiryTimerId = setTimeout((): void => {
      this.clear()
      this.options.onLabelChange()
    }, COPY_FEEDBACK_MS)
    this.options.onLabelChange()
  }

  /**
   * The text the button shows now.
   *
   * @param {object} input - The button's own label.
   * @param {string} input.idleLabel - What the button reads when no outcome shows, such as `Copy` or `Copy path`.
   * @returns {string} The outcome while it shows, else the idle label.
   */
  labelOr({ idleLabel }: { readonly idleLabel: string }): string {
    return this.feedback ?? idleLabel
  }

  /** Drops a shown outcome at once, without a redraw: the owner shows another subject or is disposed. */
  clear(): void {
    if (this.expiryTimerId !== null) clearTimeout(this.expiryTimerId)
    this.expiryTimerId = null
    this.feedback = null
  }
}
