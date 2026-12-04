import type { ModelOption, ReasoningLevel, SessionAvailability, SessionRef, SessionSettings } from '../../../shared/contract'
import { describeError } from '../app/bridgeErrors'
import { buildElement } from '../dom/buildElement'

/**
 * The model and reasoning chips under the composer (113.a.2.5 §4.5, §5.9). They render what the
 * session runs on, open a menu on click, and report the user's choice. They know nothing about
 * IPC, requests or receipts: the caller reads settings (`update`), loads models (`loadModels`) and
 * sends each choice (`onChoose`).
 */

/** What the user picked. A level pick made while a model change is pending carries that model too. */
export interface SettingsChoice {
  readonly modelName?: string
  readonly reasoningLevel?: ReasoningLevel
}

/** A requested change that the owner has not applied yet. It names the session's node too (113.a.2.9 §7.5). */
export interface PendingSettingsChange {
  readonly session: SessionRef
  readonly choice: SettingsChoice
}

export interface SettingsChipsState {
  /** Null while the first read is loading. */
  readonly settings: SessionSettings | null
  /** The change requested for the shown session, or null. */
  readonly pending: PendingSettingsChange | null
  /** What the helper said about the session. A stopped session reports false, yet its model can still be chosen. */
  readonly canChange: boolean
  readonly availability: SessionAvailability
  /**
   * Why this desktop cannot change the session's settings at all, or null when it can. A reason disables
   * both chips and is their title. The owner supplies the composer's wording (113.a.2.9 §7.3).
   */
  readonly readOnlyReason: string | null
}

export interface SettingsChipsOptions {
  /** The element the chips render into. The chips replace its children. */
  readonly root: HTMLElement
  readonly onChoose: (choice: SettingsChoice) => void
  /** Loads the signed-in models. Called each time a menu opens. */
  readonly loadModels: () => Promise<ModelOption[]>
}

/** The two chips. The command menu names one to open its picker (114.b.P §5.3). */
export type SettingsChipName = 'model' | 'reasoning'

const MISSING_VALUE: string = '—'
const PENDING_MARK: string = '…'
const HEADLESS_TITLE: string = 'Running in slo run or a workflow'
const STOPPED_TITLE: string = 'Choose a model to resume this session'
const PENDING_TITLE: string = 'Applies after queued prompts'
const FIXED_REASONING_TITLE: string = 'Reasoning is fixed for this model'
const LOADING_TITLE: string = 'Loading settings'

type ModelListState =
  | { readonly kind: 'none' }
  | { readonly kind: 'loading' }
  | { readonly kind: 'loaded'; readonly models: readonly ModelOption[] }
  | { readonly kind: 'failed'; readonly message: string }

export class SettingsChips {
  private readonly onChoose: SettingsChipsOptions['onChoose']
  private readonly loadModels: SettingsChipsOptions['loadModels']
  private readonly chipRow: HTMLElement
  private readonly menuHost: HTMLElement
  private state: SettingsChipsState = { settings: null, pending: null, canChange: false, availability: 'stopped', readOnlyReason: null }
  private openMenu: SettingsChipName | null = null
  private modelList: ModelListState = { kind: 'none' }
  /** Numbers each model load. Answers can arrive out of order, so only the newest applies. */
  private latestModelLoad: number = 0
  private filterInput: HTMLInputElement | null = null
  private menuList: HTMLElement | null = null
  private readonly closeMenuOnEscape = (event: KeyboardEvent): void => {
    if (event.key === 'Escape') this.closeMenu()
  }
  private readonly closeMenuOnOutsidePointerDown = (event: Event): void => {
    const target: EventTarget | null = event.target
    if (target instanceof Node && !this.chipRow.contains(target) && !this.menuHost.contains(target)) this.closeMenu()
  }

  constructor({ root, onChoose, loadModels }: SettingsChipsOptions) {
    this.onChoose = onChoose
    this.loadModels = loadModels
    this.chipRow = buildElement({ tagName: 'div', className: 'settings-chips', attributes: { role: 'group', 'aria-label': 'Model and reasoning' } })
    this.menuHost = buildElement({ tagName: 'div', className: 'settings-menu-host' })
    root.replaceChildren(this.chipRow, this.menuHost)
    this.renderChips()
  }

  /** Shows new settings. An open menu stays open, and its filter text is kept. */
  update(state: SettingsChipsState): void {
    this.state = state
    this.renderChips()
    this.refreshOpenMenu()
  }

  /**
   * Open one chip's menu, as a click on the chip would; an open menu stays open (114.b.P §5.3).
   *
   * @returns {boolean} True when that menu is open now; false when the chip cannot change the session.
   */
  open({ name }: { readonly name: SettingsChipName }): boolean {
    if (this.openMenu === name) return true
    if (!this.isChipOpenable({ chip: name })) return false
    this.openMenuFor({ name })
    return true
  }

  /** Closes the open menu when its chip can no longer open one, else re-renders its items. */
  private refreshOpenMenu(): void {
    if (this.openMenu !== null && !this.isChipOpenable({ chip: this.openMenu })) {
      this.closeMenu()
      return
    }
    this.renderMenuList()
  }

  private renderChips(): void {
    this.chipRow.replaceChildren(this.buildChip({ name: 'model' }), this.buildChip({ name: 'reasoning' }))
  }

  private buildChip({ name }: { readonly name: SettingsChipName }): HTMLButtonElement {
    const chip: HTMLButtonElement = buildElement({
      tagName: 'button',
      className: 'settings-chip',
      text: this.chipLabel({ name }),
      attributes: {
        type: 'button',
        'data-chip': name,
        'aria-haspopup': 'menu',
        'aria-expanded': String(this.openMenu === name),
        title: this.chipTitle({ name })
      }
    })
    chip.disabled = !this.isChipOpenable({ chip: name })
    if (this.isPending({ name })) chip.classList.add('is-pending')
    chip.addEventListener('click', (): void => this.toggleMenu({ name }))
    return chip
  }

  private chipLabel({ name }: { readonly name: SettingsChipName }): string {
    const settings: SessionSettings | null = this.state.settings
    const requested: string | undefined =
      name === 'model' ? this.state.pending?.choice.modelName : this.state.pending?.choice.reasoningLevel
    if (requested !== undefined) return `${requested}${PENDING_MARK}`
    const current: string | null = name === 'model' ? settings?.modelName ?? null : settings?.reasoningLevel ?? null
    return current ?? MISSING_VALUE
  }

  private isPending({ name }: { readonly name: SettingsChipName }): boolean {
    const choice: SettingsChoice | undefined = this.state.pending?.choice
    return name === 'model' ? choice?.modelName !== undefined : choice?.reasoningLevel !== undefined
  }

  private chipTitle({ name }: { readonly name: SettingsChipName }): string {
    if (this.isPending({ name })) return PENDING_TITLE
    if (this.state.settings === null) return LOADING_TITLE
    if (this.state.readOnlyReason !== null) return this.state.readOnlyReason
    if (this.state.availability === 'headless' || (this.state.availability === 'live' && !this.state.canChange)) return HEADLESS_TITLE
    if (this.state.availability === 'stopped') return STOPPED_TITLE
    if (name === 'reasoning' && this.isReasoningFixed()) return FIXED_REASONING_TITLE
    return name === 'model' ? 'Choose a model' : 'Choose a reasoning level'
  }

  /** Read-only states, and a model whose levels are known to be empty, cannot open a menu. */
  private isChipOpenable({ chip }: { readonly chip: SettingsChipName }): boolean {
    if (this.state.settings === null) return false
    if (this.state.readOnlyReason !== null) return false
    if (this.state.availability === 'headless') return false
    if (this.state.availability === 'stopped') return chip === 'model'
    if (!this.state.canChange) return false
    return chip === 'model' || !this.isReasoningFixed()
  }

  /** True only once the model list is loaded and says the model has no levels. Until then the chip stays openable. */
  private isReasoningFixed(): boolean {
    if (this.modelList.kind !== 'loaded') return false
    return this.levelsForReasoningMenu().length === 0
  }

  /** The pending model's levels when a model change is pending, else the current model's. */
  private levelsForReasoningMenu(): readonly ReasoningLevel[] {
    if (this.modelList.kind !== 'loaded') return []
    const modelName: string | null = this.state.pending?.choice.modelName ?? this.state.settings?.modelName ?? null
    return this.modelList.models.find((model: ModelOption): boolean => model.modelName === modelName)?.reasoningLevels ?? []
  }

  private toggleMenu({ name }: { readonly name: SettingsChipName }): void {
    if (this.openMenu === name) {
      this.closeMenu()
      return
    }
    this.open({ name })
  }

  private openMenuFor({ name }: { readonly name: SettingsChipName }): void {
    this.closeMenu()
    this.openMenu = name
    document.addEventListener('keydown', this.closeMenuOnEscape)
    document.addEventListener('pointerdown', this.closeMenuOnOutsidePointerDown)
    this.menuHost.replaceChildren(this.buildMenuShell({ name }))
    this.renderChips()
    void this.refreshModels()
  }

  private closeMenu(): void {
    if (this.openMenu === null) return
    this.openMenu = null
    this.filterInput = null
    this.menuList = null
    this.menuHost.replaceChildren()
    document.removeEventListener('keydown', this.closeMenuOnEscape)
    document.removeEventListener('pointerdown', this.closeMenuOnOutsidePointerDown)
    this.renderChips()
  }

  private buildMenuShell({ name }: { readonly name: SettingsChipName }): HTMLElement {
    const list: HTMLElement = buildElement({ tagName: 'div', className: 'settings-menu__list' })
    this.menuList = list
    const children: Node[] = []
    if (name === 'model') {
      const filter: HTMLInputElement = buildElement({
        tagName: 'input',
        className: 'settings-menu__filter',
        attributes: { type: 'search', placeholder: 'Filter models', 'aria-label': 'Filter models', autocomplete: 'off' }
      })
      filter.addEventListener('input', (): void => this.renderMenuList())
      this.filterInput = filter
      children.push(filter)
    }
    children.push(list)
    return buildElement({
      tagName: 'div',
      className: `settings-menu settings-menu--${name}`,
      attributes: { role: 'menu', 'data-menu': name },
      children
    })
  }

  /** Loads the model list. A newer load makes an older answer, or failure, obsolete. */
  private async refreshModels(): Promise<void> {
    this.latestModelLoad += 1
    const load: number = this.latestModelLoad
    if (this.modelList.kind !== 'loaded') this.modelList = { kind: 'loading' }
    this.renderMenuList()
    try {
      const models: ModelOption[] = await this.loadModels()
      if (load !== this.latestModelLoad) return
      this.modelList = { kind: 'loaded', models }
    } catch (error: unknown) {
      if (load !== this.latestModelLoad) return
      this.modelList = { kind: 'failed', message: describeError(error) }
    }
    this.renderChips()
    this.refreshOpenMenu()
  }

  private renderMenuList(): void {
    const list: HTMLElement | null = this.menuList
    if (this.openMenu === null || list === null) return
    list.replaceChildren(...this.buildMenuNodes({ name: this.openMenu }))
  }

  private buildMenuNodes({ name }: { readonly name: SettingsChipName }): Node[] {
    switch (this.modelList.kind) {
      case 'none':
      case 'loading':
        return [buildElement({ tagName: 'p', className: 'settings-menu__note', text: 'Loading…' })]
      case 'failed':
        return [buildElement({ tagName: 'p', className: 'settings-menu__note', text: `Could not load models: ${this.modelList.message}` })]
      case 'loaded':
        return name === 'model' ? this.buildModelNodes({ models: this.modelList.models }) : this.buildLevelNodes()
    }
  }

  private buildModelNodes({ models }: { readonly models: readonly ModelOption[] }): Node[] {
    const filterText: string = (this.filterInput?.value ?? '').trim().toLowerCase()
    const matching: ModelOption[] = models.filter((model: ModelOption): boolean =>
      `${model.modelName} ${model.displayName} ${model.provider}`.toLowerCase().includes(filterText)
    )
    if (matching.length === 0) return [buildElement({ tagName: 'p', className: 'settings-menu__note', text: 'No models match.' })]
    return groupByProvider({ models: matching }).flatMap(({ provider, providerModels }): Node[] => [
      buildElement({ tagName: 'p', className: 'settings-menu__group-title', text: provider }),
      ...providerModels.map((model: ModelOption): HTMLElement => this.buildModelItem({ model }))
    ])
  }

  private buildModelItem({ model }: { readonly model: ModelOption }): HTMLElement {
    const isCurrent: boolean = model.modelName === this.state.settings?.modelName
    const item: HTMLElement = buildElement({
      tagName: 'button',
      className: isCurrent ? 'settings-menu__item is-current' : 'settings-menu__item',
      text: model.displayName,
      attributes: { type: 'button', role: 'menuitem', 'data-model-name': model.modelName, title: model.modelName }
    })
    item.addEventListener('click', (): void => this.choose({ choice: { modelName: model.modelName } }))
    return item
  }

  private buildLevelNodes(): Node[] {
    const levels: readonly ReasoningLevel[] = this.levelsForReasoningMenu()
    if (levels.length === 0) return [buildElement({ tagName: 'p', className: 'settings-menu__note', text: FIXED_REASONING_TITLE })]
    return levels.map((level: ReasoningLevel): HTMLElement => {
      const item: HTMLElement = buildElement({
        tagName: 'button',
        className: level === this.state.settings?.reasoningLevel ? 'settings-menu__item is-current' : 'settings-menu__item',
        text: level,
        attributes: { type: 'button', role: 'menuitem', 'data-reasoning-level': level }
      })
      item.addEventListener('click', (): void => this.choose({ choice: this.levelChoice({ level }) }))
      return item
    })
  }

  /** A level picked while a model change is pending keeps that model, because a second request would replace the first. */
  private levelChoice({ level }: { readonly level: ReasoningLevel }): SettingsChoice {
    const pendingModel: string | undefined = this.state.pending?.choice.modelName
    return pendingModel === undefined ? { reasoningLevel: level } : { modelName: pendingModel, reasoningLevel: level }
  }

  private choose({ choice }: { readonly choice: SettingsChoice }): void {
    this.closeMenu()
    this.onChoose(choice)
  }
}

function groupByProvider({ models }: { readonly models: readonly ModelOption[] }): { provider: string; providerModels: ModelOption[] }[] {
  const groups: Map<string, ModelOption[]> = new Map()
  for (const model of models) groups.set(model.provider, [...(groups.get(model.provider) ?? []), model])
  return [...groups.entries()].map(([provider, providerModels]) => ({ provider, providerModels }))
}
