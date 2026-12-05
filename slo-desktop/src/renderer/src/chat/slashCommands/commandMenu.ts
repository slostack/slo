import type { SlashCommand } from '../../../../shared/contract'
import { describeError } from '../../app/bridgeErrors'
import { buildElement } from '../../dom/buildElement'
import type { SettingsChipName } from '../settingsChips'
import type { SlashCommandSource } from './slashCommandSource'

/**
 * The composer's `/` button: every slash command one click away (114.b.P §5.3). The menu decides what a pick
 * means and reports it; the composer sends, drafts or opens a settings picker.
 */

/** What a pick asks the composer to do. */
export type CommandMenuPick =
  | { readonly kind: 'send'; readonly text: string }
  | { readonly kind: 'draft'; readonly text: string }
  /** `fallbackDraft` goes into the composer when the picker cannot open, as in a stopped session. */
  | { readonly kind: 'open-settings-picker'; readonly picker: SettingsChipName; readonly fallbackDraft: string }

/** What picking a command does: a pick, or a second list of its argument choices. */
export type CommandMenuStep = CommandMenuPick | { readonly kind: 'choose-argument'; readonly command: SlashCommand }

/** Commands whose argument has its own picker already: the model and reasoning chips (113.a.2.5). */
const SETTINGS_PICKER_BY_COMMAND: Readonly<Record<string, SettingsChipName>> = { model: 'model', reasoning: 'reasoning' }

/**
 * Decide what picking a command does (114.b.P §5.3 table).
 *
 * @param {{ command: SlashCommand }} options - The picked command.
 * @returns {CommandMenuStep} Open its settings picker, choose an argument, send it, or draft it for a typed argument.
 */
export function commandMenuStepOf({ command }: { readonly command: SlashCommand }): CommandMenuStep {
  const commandLine: string = `/${command.name}`
  if (Object.hasOwn(SETTINGS_PICKER_BY_COMMAND, command.name)) {
    return { kind: 'open-settings-picker', picker: SETTINGS_PICKER_BY_COMMAND[command.name], fallbackDraft: `${commandLine} ` }
  }
  if (command.argumentChoices.length > 0) return { kind: 'choose-argument', command }
  if (command.argumentMode === 'none') return { kind: 'send', text: commandLine }
  return { kind: 'draft', text: `${commandLine} ` }
}

export interface CommandMenuOptions {
  readonly source: SlashCommandSource
  readonly onPick: (pick: CommandMenuPick) => void
}

type CommandListState =
  | { readonly kind: 'loading' }
  | { readonly kind: 'loaded'; readonly commands: readonly SlashCommand[] }
  | { readonly kind: 'failed'; readonly message: string }

/** Which list the open menu shows: every command, or one command's argument choices. */
type CommandMenuLevel = { readonly kind: 'commands' } | { readonly kind: 'arguments'; readonly command: SlashCommand }

export class CommandMenu {
  /** The button and, while open, the menu. The composer places it in its bar. */
  readonly element: HTMLElement
  private readonly source: SlashCommandSource
  private readonly onPick: CommandMenuOptions['onPick']
  private readonly button: HTMLButtonElement
  /** Null while the menu is closed. */
  private level: CommandMenuLevel | null = null
  private commandList: CommandListState = { kind: 'loading' }
  /** Numbers each load. Only the newest answer applies. */
  private latestLoad: number = 0
  private filterInput: HTMLInputElement | null = null
  private menuList: HTMLElement | null = null
  private readonly closeOnEscape = (event: KeyboardEvent): void => {
    if (event.key === 'Escape') this.close()
  }
  private readonly closeOnOutsidePointerDown = (event: Event): void => {
    const target: EventTarget | null = event.target
    if (target instanceof Node && !this.element.contains(target)) this.close()
  }

  constructor({ source, onPick }: CommandMenuOptions) {
    this.source = source
    this.onPick = onPick
    this.button = buildElement({
      tagName: 'button',
      className: 'command-menu__button',
      text: '/',
      attributes: { type: 'button', 'aria-haspopup': 'menu', 'aria-expanded': 'false', 'aria-label': 'Slash commands', title: 'Slash commands' }
    })
    this.button.addEventListener('click', (): void => this.toggle())
    this.element = buildElement({ tagName: 'div', className: 'command-menu-anchor', children: [this.button] })
  }

  /** A disabled menu closes and its button cannot open it. */
  setEnabled({ isEnabled }: { readonly isEnabled: boolean }): void {
    this.button.disabled = !isEnabled
    if (!isEnabled) this.close()
  }

  close(): void {
    if (this.level === null) return
    this.level = null
    this.filterInput = null
    this.menuList = null
    this.element.replaceChildren(this.button)
    this.button.setAttribute('aria-expanded', 'false')
    document.removeEventListener('keydown', this.closeOnEscape)
    document.removeEventListener('pointerdown', this.closeOnOutsidePointerDown)
  }

  private toggle(): void {
    if (this.level !== null) {
      this.close()
      return
    }
    this.open()
  }

  private open(): void {
    document.addEventListener('keydown', this.closeOnEscape)
    document.addEventListener('pointerdown', this.closeOnOutsidePointerDown)
    this.button.setAttribute('aria-expanded', 'true')
    this.showLevel({ level: { kind: 'commands' } })
    void this.loadCommands()
  }

  private async loadCommands(): Promise<void> {
    this.latestLoad += 1
    const load: number = this.latestLoad
    if (this.commandList.kind !== 'loaded') this.commandList = { kind: 'loading' }
    this.renderList()
    try {
      const commands: readonly SlashCommand[] = await this.source.commands()
      if (load === this.latestLoad) this.commandList = { kind: 'loaded', commands }
    } catch (error: unknown) {
      if (load === this.latestLoad) this.commandList = { kind: 'failed', message: describeError(error) }
    }
    this.renderList()
  }

  /** Builds the menu for a level: a filter over every command, or a back row over one command's choices. */
  private showLevel({ level }: { readonly level: CommandMenuLevel }): void {
    this.level = level
    const list: HTMLElement = buildElement({ tagName: 'div', className: 'command-menu__list' })
    this.menuList = list
    const head: HTMLElement = this.buildLevelHead({ level })
    this.element.replaceChildren(
      this.button,
      buildElement({ tagName: 'div', className: 'command-menu', attributes: { role: 'menu', 'aria-label': 'Slash commands' }, children: [head, list] })
    )
    this.renderList()
    this.filterInput?.focus()
  }

  /** The filter field over every command, or the way back from one command's choices. */
  private buildLevelHead({ level }: { readonly level: CommandMenuLevel }): HTMLElement {
    if (level.kind === 'arguments') {
      this.filterInput = null
      return this.buildBackRow({ command: level.command })
    }
    this.filterInput = this.buildFilter()
    return this.filterInput
  }

  private buildFilter(): HTMLInputElement {
    const filter: HTMLInputElement = buildElement({
      tagName: 'input',
      className: 'command-menu__filter',
      attributes: { type: 'search', placeholder: 'Filter commands', 'aria-label': 'Filter commands', autocomplete: 'off' }
    })
    filter.addEventListener('input', (): void => this.renderList())
    return filter
  }

  private buildBackRow({ command }: { readonly command: SlashCommand }): HTMLElement {
    const back: HTMLElement = buildElement({
      tagName: 'button',
      className: 'command-menu__back',
      text: `‹ /${command.name}`,
      attributes: { type: 'button', title: 'All commands' }
    })
    back.addEventListener('click', (): void => this.showLevel({ level: { kind: 'commands' } }))
    return back
  }

  private renderList(): void {
    if (this.level === null || this.menuList === null) return
    this.menuList.replaceChildren(...this.buildListNodes({ level: this.level }))
  }

  private buildListNodes({ level }: { readonly level: CommandMenuLevel }): Node[] {
    if (level.kind === 'arguments') return this.buildArgumentItems({ command: level.command })
    switch (this.commandList.kind) {
      case 'loading':
        return [buildNote({ text: 'Loading…' })]
      case 'failed':
        return [buildNote({ text: `Could not load commands: ${this.commandList.message}` })]
      case 'loaded':
        return this.buildCommandItems({ commands: this.commandList.commands })
    }
  }

  private buildCommandItems({ commands }: { readonly commands: readonly SlashCommand[] }): Node[] {
    const filterText: string = (this.filterInput?.value ?? '').trim().toLowerCase()
    const matching: readonly SlashCommand[] = commands.filter((command: SlashCommand): boolean =>
      [command.name, ...command.aliases, command.description].join(' ').toLowerCase().includes(filterText)
    )
    if (matching.length === 0) return [buildNote({ text: 'No commands match.' })]
    return matching.map((command: SlashCommand): HTMLElement => {
      const item: HTMLElement = buildItem({
        label: command.argumentHint === null ? `/${command.name}` : `/${command.name} ${command.argumentHint}`,
        detail: command.description,
        attributes: { 'data-command': command.name }
      })
      item.addEventListener('click', (): void => this.takeStep({ step: commandMenuStepOf({ command }) }))
      return item
    })
  }

  /** The bare command first (every enumerated command also runs without an argument), then each choice. */
  private buildArgumentItems({ command }: { readonly command: SlashCommand }): Node[] {
    return ['', ...command.argumentChoices].map((choice: string): HTMLElement => {
      const commandLine: string = choice === '' ? `/${command.name}` : `/${command.name} ${choice}`
      const item: HTMLElement = buildItem({
        label: choice === '' ? `/${command.name}` : choice,
        detail: choice === '' ? 'without an argument' : commandLine,
        attributes: { 'data-argument': choice }
      })
      item.addEventListener('click', (): void => this.takeStep({ step: { kind: 'send', text: commandLine } }))
      return item
    })
  }

  private takeStep({ step }: { readonly step: CommandMenuStep }): void {
    if (step.kind === 'choose-argument') {
      this.showLevel({ level: { kind: 'arguments', command: step.command } })
      return
    }
    this.close()
    this.onPick(step)
  }
}

function buildItem({
  label,
  detail,
  attributes
}: {
  readonly label: string
  readonly detail: string
  readonly attributes: Readonly<Record<string, string>>
}): HTMLElement {
  return buildElement({
    tagName: 'button',
    className: 'command-menu__item',
    attributes: { type: 'button', role: 'menuitem', ...attributes },
    children: [
      buildElement({ tagName: 'span', className: 'command-menu__label', text: label }),
      buildElement({ tagName: 'span', className: 'command-menu__detail', text: detail })
    ]
  })
}

function buildNote({ text }: { readonly text: string }): HTMLElement {
  return buildElement({ tagName: 'p', className: 'command-menu__note', text })
}
