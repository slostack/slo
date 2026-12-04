/**
 * Copy for chat cards (113.a.2.7 §6): every Copy button goes through the bridge's `copyText`, the only clipboard
 * path, and shows the outcome on its own button until the chat renders again.
 */

/** Puts text on the system clipboard (the bridge's `copyText`). Rejects when it cannot. */
export type CopyText = (input: { readonly text: string }) => Promise<void>

export const COPIED_LABEL: string = 'Copied'
export const COPY_FAILED_LABEL: string = 'Copy failed'

/** What a Copy button shows after a click. */
export type CopyFeedback = typeof COPIED_LABEL | typeof COPY_FAILED_LABEL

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
