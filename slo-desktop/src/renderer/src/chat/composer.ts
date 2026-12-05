import { PROMPT_TEXT_MAX_CHARS } from '../../../shared/contract'
import { buildElement } from '../dom/buildElement'
import type { SettingsChipName } from './settingsChips'
import { CommandMenu, type CommandMenuPick } from './slashCommands/commandMenu'
import { SlashAutocomplete } from './slashCommands/slashAutocomplete'
import type { SlashCommandSource } from './slashCommands/slashCommandSource'

/**
 * The prompt composer (113.a.2.2 §5.6). It owns the draft, the submit keys and the send guard.
 * It knows nothing about sessions, IPC or the transcript. The caller sets availability (`update`),
 * sends each submission (`onSubmit`) and puts a failed draft back (`restoreDraft`).
 */

export interface ComposerSubmission {
  /** The draft with surrounding whitespace removed. Never blank, never over PROMPT_TEXT_MAX_CHARS. */
  readonly text: string
  /** A new UUID for each submitted draft. A resend of the same prompt must reuse it (113.a.2.2 §2.3). */
  readonly clientMessageId: string
}

export interface ComposerAvailability {
  readonly enabled: boolean
  /** Shown under the bar while the composer is disabled. Null shows nothing. */
  readonly reason: string | null
  /** Label of a button shown beside the reason while disabled, such as "Back to Main" (114 §5.6). Absent shows none. */
  readonly actionLabel?: string
}

/** The slash-command help the composer offers (114.b.P): autocomplete while typing and the `/` command menu. */
export interface ComposerSlashCommands {
  readonly source: SlashCommandSource
  /**
   * Opens the model or reasoning chip menu for `/model` or `/reasoning` picked in the command menu.
   * Returns false when the chip cannot open; the composer then drafts the command instead.
   */
  readonly openSettingsPicker: (input: { readonly picker: SettingsChipName }) => boolean
}

export interface ComposerOptions {
  /** The element the composer renders into. The composer replaces its children. */
  readonly root: HTMLElement
  /**
   * Sends one submission. The caller handles its own failures, for example with `restoreDraft`.
   * The composer re-enables once the promise settles, whether it resolved or rejected.
   */
  readonly onSubmit: (submission: ComposerSubmission) => Promise<void>
  /** The action button beside the reason was clicked. Without it the button does nothing. */
  readonly onAction?: () => void
  /** 114.b.P: slash autocomplete and the command menu. Without it the composer offers neither. */
  readonly slashCommands?: ComposerSlashCommands
}

export interface RestoreDraftInput {
  readonly text: string
}

/** The browser reports IME key presses with this legacy key code. */
const IME_KEY_CODE: number = 229
/** A literal type, so `createElementNS` returns the SVG element types instead of `Element`. */
const SVG_NAMESPACE: 'http://www.w3.org/2000/svg' = 'http://www.w3.org/2000/svg'
const TEXTAREA_MAX_HEIGHT_PX: number = 240

export class Composer {
  private readonly onSubmit: ComposerOptions['onSubmit']
  private readonly textarea: HTMLTextAreaElement
  private readonly sendButton: HTMLButtonElement
  private readonly reasonElement: HTMLElement
  private readonly actionButton: HTMLButtonElement
  /** 114.b.P: null when the caller gave no slash commands. */
  private readonly slashAutocomplete: SlashAutocomplete | null
  private readonly commandMenu: CommandMenu | null
  private readonly openSettingsPicker: ComposerSlashCommands['openSettingsPicker'] | null
  /** Starts disabled, so a composer whose caller never reports availability cannot send. */
  private availability: ComposerAvailability = { enabled: false, reason: null }
  /** True from the moment a submission starts until `onSubmit` settles. Blocks a second send. */
  private isSubmitting: boolean = false

  constructor({ root, onSubmit, onAction, slashCommands }: ComposerOptions) {
    this.onSubmit = onSubmit
    const dom: ComposerDom = buildComposerDom()
    this.textarea = dom.textarea
    this.sendButton = dom.sendButton
    this.reasonElement = dom.reasonElement
    this.actionButton = dom.actionButton
    this.actionButton.addEventListener('click', (): void => onAction?.())
    this.slashAutocomplete = slashCommands === undefined ? null : new SlashAutocomplete({ textarea: this.textarea, source: slashCommands.source })
    this.commandMenu =
      slashCommands === undefined ? null : new CommandMenu({ source: slashCommands.source, onPick: (pick: CommandMenuPick): void => this.takeCommandMenuPick({ pick }) })
    this.openSettingsPicker = slashCommands?.openSettingsPicker ?? null
    if (this.slashAutocomplete !== null) dom.form.prepend(this.slashAutocomplete.element)
    if (this.commandMenu !== null) dom.bar.prepend(this.commandMenu.element)
    root.replaceChildren(dom.form, dom.foot)

    dom.form.addEventListener('submit', (event: Event): void => {
      event.preventDefault()
      void this.submitDraft()
    })
    this.textarea.addEventListener('keydown', (event: KeyboardEvent): void => this.handleKeyDown({ event }))
    this.textarea.addEventListener('input', (): void => {
      this.render()
      void this.slashAutocomplete?.refresh()
    })
    this.render()
  }

  /** Sets whether the composer accepts sends. A disabled composer keeps its draft. */
  update(availability: ComposerAvailability): void {
    this.availability = availability
    this.render()
  }

  /**
   * Puts a failed draft back. An empty composer takes the text. Otherwise the text goes above what
   * the user typed during the send, so neither is lost.
   *
   * Use this only when the failed send wrote no prompt row. A send that may have been written
   * (state `unknown`) must not be restored, because a second send would run the prompt again.
   */
  restoreDraft({ text }: RestoreDraftInput): void {
    const currentDraft: string = this.textarea.value
    this.textarea.value = currentDraft.trim() === '' ? text : `${text}\n${currentDraft}`
    this.render()
  }

  focus(): void {
    this.textarea.focus()
  }

  private handleKeyDown({ event }: { readonly event: KeyboardEvent }): void {
    if (this.slashAutocomplete?.handleKeyDown({ event }) === true) return
    if (!isSubmitKey({ event })) return
    // Enter never inserts a newline, even when the draft is blank or the send is blocked.
    event.preventDefault()
    void this.submitDraft()
  }

  private async submitDraft(): Promise<void> {
    if (!this.canSubmit()) return
    const text: string = this.draftText()
    this.textarea.value = ''
    this.slashAutocomplete?.close()
    await this.submitText({ text })
  }

  /** Sends one text through `onSubmit` with a new id, blocking a second send until it settles. */
  private async submitText({ text }: { readonly text: string }): Promise<void> {
    const submission: ComposerSubmission = { text, clientMessageId: crypto.randomUUID() }
    this.isSubmitting = true
    this.render()
    try {
      await this.onSubmit(submission)
    } finally {
      this.isSubmitting = false
      this.render()
    }
  }

  /**
   * Carries out a command-menu pick (114.b.P §5.3). A send takes the normal send path but leaves the draft
   * alone; a draft replaces it, so the user types the argument.
   */
  private takeCommandMenuPick({ pick }: { readonly pick: CommandMenuPick }): void {
    switch (pick.kind) {
      case 'send':
        if (this.availability.enabled && !this.isSubmitting) void this.submitText({ text: pick.text })
        return
      case 'draft':
        this.replaceDraft({ text: pick.text })
        return
      case 'open-settings-picker':
        if (this.openSettingsPicker?.({ picker: pick.picker }) !== true) this.replaceDraft({ text: pick.fallbackDraft })
        return
    }
  }

  /** Puts text in the draft with the caret at its end, and fires `input` like typing would. */
  private replaceDraft({ text }: { readonly text: string }): void {
    this.textarea.value = text
    this.textarea.focus()
    this.textarea.setSelectionRange(text.length, text.length)
    this.textarea.dispatchEvent(new Event('input', { bubbles: true }))
  }

  private canSubmit(): boolean {
    return this.availability.enabled && !this.isSubmitting && isDraftSendable({ text: this.draftText() })
  }

  private draftText(): string {
    return this.textarea.value.trim()
  }

  private render(): void {
    this.textarea.disabled = !this.availability.enabled
    this.sendButton.disabled = !this.canSubmit()
    this.commandMenu?.setEnabled({ isEnabled: this.availability.enabled })
    if (!this.availability.enabled) this.slashAutocomplete?.close()
    this.reasonElement.textContent = this.reasonText()
    this.renderAction()
    this.resizeTextarea()
  }

  /** The action button shows only while the composer is disabled and the availability names an action. */
  private renderAction(): void {
    const actionLabel: string | undefined = this.availability.enabled ? undefined : this.availability.actionLabel
    this.actionButton.hidden = actionLabel === undefined
    this.actionButton.textContent = actionLabel ?? ''
  }

  /** The reason the user cannot send. Availability wins over the draft-length message. */
  private reasonText(): string {
    if (!this.availability.enabled) return this.availability.reason ?? ''
    if (countCharacters({ text: this.draftText() }) > PROMPT_TEXT_MAX_CHARS) {
      return `Prompt is over ${PROMPT_TEXT_MAX_CHARS} characters.`
    }
    return ''
  }

  private resizeTextarea(): void {
    this.textarea.style.height = 'auto'
    this.textarea.style.height = `${Math.min(this.textarea.scrollHeight, TEXTAREA_MAX_HEIGHT_PX)}px`
  }
}

interface ComposerDom {
  readonly form: HTMLFormElement
  /** The row under the text field: the command menu (114.b.P) and the send button. */
  readonly bar: HTMLElement
  readonly textarea: HTMLTextAreaElement
  readonly sendButton: HTMLButtonElement
  readonly reasonElement: HTMLElement
  readonly actionButton: HTMLButtonElement
  readonly foot: HTMLElement
}

/** Builds the composer's elements without attaching them. The caller places them and wires events. */
function buildComposerDom(): ComposerDom {
  const textarea: HTMLTextAreaElement = buildElement({
    tagName: 'textarea',
    attributes: { rows: '1', 'aria-label': 'Message', placeholder: 'Message Slo' }
  })
  const sendButton: HTMLButtonElement = buildElement({
    tagName: 'button',
    className: 'btn-send',
    attributes: { type: 'submit', 'aria-label': 'Send', title: 'Send (Enter)' },
    children: [buildArrowUpIcon()]
  })
  const reasonElement: HTMLElement = buildElement({
    tagName: 'span',
    className: 'composer-foot__reason',
    attributes: { 'aria-live': 'polite' }
  })
  const actionButton: HTMLButtonElement = buildElement({
    tagName: 'button',
    className: 'btn composer-foot__action',
    attributes: { type: 'button', hidden: '' }
  })
  const bar: HTMLElement = buildElement({ tagName: 'div', className: 'composer__bar', children: [sendButton] })
  const form: HTMLFormElement = buildElement({
    tagName: 'form',
    className: 'composer',
    attributes: { 'aria-label': 'Message Slo', autocomplete: 'off' },
    children: [textarea, bar]
  })
  const foot: HTMLElement = buildElement({
    tagName: 'div',
    className: 'composer-foot',
    children: [
      reasonElement,
      actionButton,
      buildElement({
        tagName: 'span',
        className: 'keys',
        children: [
          buildElement({ tagName: 'kbd', text: '↵' }),
          ' send · ',
          buildElement({ tagName: 'kbd', text: '⇧↵' }),
          ' newline'
        ]
      })
    ]
  })
  return { form, bar, textarea, sendButton, reasonElement, actionButton, foot }
}

/**
 * Enter submits. Shift+Enter keeps its newline. A key press during IME composition belongs to the
 * IME, so it never submits.
 */
function isSubmitKey({ event }: { readonly event: KeyboardEvent }): boolean {
  if (event.key !== 'Enter' || event.shiftKey) return false
  return !event.isComposing && event.keyCode !== IME_KEY_CODE
}

function isDraftSendable({ text }: { readonly text: string }): boolean {
  const characterCount: number = countCharacters({ text })
  return characterCount > 0 && characterCount <= PROMPT_TEXT_MAX_CHARS
}

/** Counts code points, which is how the Slo side measures PROMPT_TEXT_MAX_CHARS. UTF-16 length would overcount emoji. */
function countCharacters({ text }: { readonly text: string }): number {
  return [...text].length
}

function buildArrowUpIcon(): SVGSVGElement {
  const svg: SVGSVGElement = document.createElementNS(SVG_NAMESPACE, 'svg')
  svg.setAttribute('viewBox', '0 0 16 16')
  svg.setAttribute('aria-hidden', 'true')
  const path: SVGPathElement = document.createElementNS(SVG_NAMESPACE, 'path')
  path.setAttribute('d', 'M8 13V3.5M3.5 8 8 3.5 12.5 8')
  svg.append(path)
  return svg
}
