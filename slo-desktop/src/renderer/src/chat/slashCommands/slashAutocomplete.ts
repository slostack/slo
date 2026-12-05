import { buildElement } from '../../dom/buildElement'
import { EMPTY_SLASH_COMPLETION, type SlashCompletion, type SlashCompletionRow } from './slashCompletion'
import type { SlashCommandSource } from './slashCommandSource'

/** The browser reports IME key presses with this legacy key code. */
const IME_KEY_CODE: number = 229

export interface SlashAutocompleteOptions {
  /** The composer's text field. The autocomplete reads its draft and writes accepted rows into it. */
  readonly textarea: HTMLTextAreaElement
  readonly source: SlashCommandSource
}

/**
 * The list above the composer while a slash line is typed (114.b.P §5.2).
 *
 * The composer places {@link element}, calls {@link refresh} after each edit and offers each key press to
 * {@link handleKeyDown} first. An accepted row replaces the draft and fires the textarea's `input` event, so the
 * composer re-renders and the argument rows follow. Answers that arrive out of order are dropped.
 */
export class SlashAutocomplete {
  /** The popup. Hidden while there is nothing to offer. */
  readonly element: HTMLElement
  private readonly textarea: HTMLTextAreaElement
  private readonly source: SlashCommandSource
  private completion: SlashCompletion = EMPTY_SLASH_COMPLETION
  private highlightIndex: number = 0
  /** True once the user moved the highlight: Enter then accepts that row even when the draft is complete. */
  private hasMovedHighlight: boolean = false
  /** The draft Escape closed the popup on. It stays closed until the draft changes. */
  private dismissedDraft: string | null = null
  /** Numbers each refresh. Only the newest answer is shown. */
  private latestRefresh: number = 0

  constructor({ textarea, source }: SlashAutocompleteOptions) {
    this.textarea = textarea
    this.source = source
    this.element = buildElement({
      tagName: 'div',
      className: 'slash-popup',
      attributes: { role: 'listbox', 'aria-label': 'Slash commands', hidden: '' }
    })
    this.textarea.setAttribute('aria-autocomplete', 'list')
    this.textarea.setAttribute('aria-expanded', 'false')
  }

  /** Re-read the draft and show what it offers. A disabled composer offers nothing. */
  async refresh(): Promise<void> {
    this.latestRefresh += 1
    const refresh: number = this.latestRefresh
    const draft: string = this.textarea.value
    if (this.textarea.disabled || draft === this.dismissedDraft) {
      this.show({ completion: EMPTY_SLASH_COMPLETION })
      return
    }
    this.dismissedDraft = null
    const completion: SlashCompletion = await this.source.completionFor({ draft })
    if (refresh === this.latestRefresh) this.show({ completion })
  }

  /** Hide the popup and drop any answer still on its way. */
  close(): void {
    this.latestRefresh += 1
    this.show({ completion: EMPTY_SLASH_COMPLETION })
  }

  /**
   * Use a key press while the popup shows: arrows move, Tab accepts, Enter accepts unless the draft is already a
   * whole command line, Escape closes. A key during IME composition belongs to the IME.
   *
   * @returns {boolean} True when the key was used; the caller then does nothing more with it.
   */
  handleKeyDown({ event }: { readonly event: KeyboardEvent }): boolean {
    if (!this.isOpen() || event.isComposing || event.keyCode === IME_KEY_CODE || event.shiftKey) return false
    const isUsed: boolean = this.respondToKey({ key: event.key })
    if (isUsed) event.preventDefault()
    return isUsed
  }

  /** Moves, accepts or closes for one key. False leaves the key to the composer. */
  private respondToKey({ key }: { readonly key: string }): boolean {
    switch (key) {
      case 'ArrowDown':
        this.moveHighlight({ delta: 1 })
        return true
      case 'ArrowUp':
        this.moveHighlight({ delta: -1 })
        return true
      case 'Tab':
        this.acceptHighlighted()
        return true
      case 'Enter':
        if (this.completion.isDraftComplete && !this.hasMovedHighlight) return false
        this.acceptHighlighted()
        return true
      case 'Escape':
        this.dismissedDraft = this.textarea.value
        this.close()
        return true
      default:
        return false
    }
  }

  private isOpen(): boolean {
    return this.completion.rows.length > 0
  }

  private show({ completion }: { readonly completion: SlashCompletion }): void {
    this.completion = completion
    this.highlightIndex = 0
    this.hasMovedHighlight = false
    this.element.hidden = !this.isOpen()
    this.textarea.setAttribute('aria-expanded', String(this.isOpen()))
    this.renderRows()
  }

  private moveHighlight({ delta }: { readonly delta: number }): void {
    const rowCount: number = this.completion.rows.length
    this.highlightIndex = (this.highlightIndex + delta + rowCount) % rowCount
    this.hasMovedHighlight = true
    this.renderRows()
    this.element.children[this.highlightIndex]?.scrollIntoView?.({ block: 'nearest' })
  }

  private acceptHighlighted(): void {
    const row: SlashCompletionRow | undefined = this.completion.rows[this.highlightIndex]
    if (row !== undefined) this.accept({ row })
  }

  /** Writes the row into the draft with the caret at its end, then fires `input` like typing would. */
  private accept({ row }: { readonly row: SlashCompletionRow }): void {
    this.textarea.value = row.replacement
    this.textarea.setSelectionRange(row.replacement.length, row.replacement.length)
    this.textarea.focus()
    this.textarea.dispatchEvent(new Event('input', { bubbles: true }))
  }

  private renderRows(): void {
    this.element.replaceChildren(
      ...this.completion.rows.map((row: SlashCompletionRow, index: number): HTMLElement => this.buildRow({ row, isHighlighted: index === this.highlightIndex }))
    )
  }

  private buildRow({ row, isHighlighted }: { readonly row: SlashCompletionRow; readonly isHighlighted: boolean }): HTMLElement {
    const children: Node[] = [buildElement({ tagName: 'span', className: 'slash-popup__label', text: row.label })]
    if (row.detail !== null) children.push(buildElement({ tagName: 'span', className: 'slash-popup__detail', text: row.detail }))
    const element: HTMLElement = buildElement({
      tagName: 'div',
      className: 'slash-popup__row',
      attributes: { role: 'option', 'aria-selected': String(isHighlighted) },
      children
    })
    // Keep the caret in the textarea: a pointer press on a row must not move focus.
    element.addEventListener('pointerdown', (event: Event): void => event.preventDefault())
    element.addEventListener('click', (): void => this.accept({ row }))
    return element
  }
}
