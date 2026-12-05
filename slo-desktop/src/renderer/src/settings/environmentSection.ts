import type { SettingsBridge, SloSetting, SloSettingChange, SloSettingKind, SloSettingsView } from '../../../shared/contract'
import { bridgeErrorCodeOf } from '../app/bridgeErrors'
import { buildElement } from '../dom/buildElement'
import { describeSettingsFailure, type ReportStatus, type SettingsNode, type SettingsSection } from './settingsSection'
import { SloSettingsDraft } from './sloSettingsDraft'

type EnvironmentAction = 'save' | 'discard'
type SettingAction = 'reveal' | 'remove'
type SettingField = HTMLInputElement | HTMLSelectElement

export interface EnvironmentSectionOptions {
  readonly bridge: SettingsBridge
  readonly report: ReportStatus
}

const SAVED_MESSAGE: string = 'Saved. Slo processes started on this node from now on use these values.'

/** Field builders by kind: words and flags are a select, everything else a one-line input. */
const FIELD_BUILDERS: Readonly<Record<SloSettingKind, (input: { readonly setting: SloSetting }) => SettingField>> = {
  path: ({ setting }) => buildTextField({ setting, inputMode: 'text' }),
  text: ({ setting }) => buildTextField({ setting, inputMode: 'text' }),
  integer: ({ setting }) => buildTextField({ setting, inputMode: 'numeric' }),
  number: ({ setting }) => buildTextField({ setting, inputMode: 'decimal' }),
  secret: ({ setting }) => buildTextField({ setting, inputMode: 'text' }),
  flag: ({ setting }) => buildSelectField({ setting, options: [['1', 'On'], ['0', 'Off']] }),
  choice: ({ setting }) => buildSelectField({ setting, options: setting.choices.map((choice: string): [string, string] => [choice, choice]) })
}

/**
 * The Environment section of the Settings page (114.b.S): every Slo setting of one node, grouped, with what is saved
 * and what the node's environment sets, and one Save for all edits.
 *
 * A save names the revision the page read, so an edit made elsewhere in between is a conflict: the page reloads and
 * keeps the user's edits for a second Save. A saved secret is never in the page until Show asks the helper for it.
 */
export class EnvironmentSection implements SettingsSection {
  readonly element: HTMLElement
  private readonly options: EnvironmentSectionOptions
  private readonly groupsElement: HTMLElement = buildElement({ tagName: 'div', className: 'settings-groups' })
  private readonly fileElement: HTMLElement = buildElement({ tagName: 'p', className: 'settings-file' })
  private readonly saveButton: HTMLButtonElement = buildActionButton({ action: 'save', label: 'Save', className: 'btn btn--primary' })
  private readonly discardButton: HTMLButtonElement = buildActionButton({ action: 'discard', label: 'Discard', className: 'btn' })
  private readonly draft: SloSettingsDraft = new SloSettingsDraft()
  /** Secrets the user chose to Show, by name. Dropped on Hide, a save, a reload and another node. */
  private readonly revealedSecrets: Map<string, string> = new Map()
  private node: SettingsNode | null = null
  private view: SloSettingsView | null = null
  private isSaving: boolean = false

  constructor(options: EnvironmentSectionOptions) {
    this.options = options
    this.element = buildElement({
      tagName: 'section',
      className: 'environment-section',
      attributes: { 'aria-label': 'Environment' },
      children: [
        buildElement({ tagName: 'h2', className: 'settings-heading', text: 'Environment' }),
        buildElement({
          tagName: 'p',
          className: 'settings-intro',
          text: 'Values Slo reads from its environment, saved on this node. A value set in the environment of a Slo process wins over a saved one.'
        }),
        this.groupsElement,
        buildElement({ tagName: 'div', className: 'settings-actions', children: [this.saveButton, this.discardButton, this.fileElement] })
      ]
    })
    this.element.addEventListener('input', (event: Event): void => this.recordTyping({ event }))
    this.element.addEventListener('change', (event: Event): void => this.recordTyping({ event }))
    this.element.addEventListener('click', (event: MouseEvent): void => this.handleClick({ event }))
    this.updateActions()
  }

  async showNode({ node }: { readonly node: SettingsNode }): Promise<void> {
    if (this.node?.nodeId !== node.nodeId) this.draft.clear()
    this.node = node
    this.revealedSecrets.clear()
    await this.reload({ node })
  }

  /** Reads the node's settings and redraws; edits in the draft stay. A failure clears the form and reports. */
  private async reload({ node }: { readonly node: SettingsNode }): Promise<void> {
    try {
      this.view = await this.options.bridge.readSloSettings({ nodeId: node.nodeId })
    } catch (error: unknown) {
      this.view = null
      this.options.report({ message: describeSettingsFailure({ error, node }) })
    }
    this.render()
  }

  private async save(): Promise<void> {
    const node: SettingsNode | null = this.node
    const view: SloSettingsView | null = this.view
    const changes: SloSettingChange[] = view === null ? [] : this.draft.changesAgainst({ view })
    if (node === null || view === null || changes.length === 0 || this.isSaving) return
    this.isSaving = true
    this.updateActions()
    try {
      this.view = await this.options.bridge.saveSloSettings({ nodeId: node.nodeId, revision: view.revision, changes })
      this.draft.clear()
      this.revealedSecrets.clear()
      this.render()
      this.options.report({ message: SAVED_MESSAGE })
    } catch (error: unknown) {
      if (bridgeErrorCodeOf(error) === 'file_changed') await this.reload({ node })
      this.options.report({ message: describeSettingsFailure({ error, node }) })
    } finally {
      this.isSaving = false
      this.updateActions()
    }
  }

  private discard(): void {
    this.draft.clear()
    this.render()
    this.options.report({ message: '' })
  }

  /** Show asks the helper for the saved secret; Hide forgets it. Typed text in the field stays either way. */
  private async toggleReveal({ name }: { readonly name: string }): Promise<void> {
    const node: SettingsNode | null = this.node
    if (node === null) return
    if (this.revealedSecrets.delete(name)) {
      this.render()
      return
    }
    try {
      const value: string | null = await this.options.bridge.revealSloSetting({ nodeId: node.nodeId, name })
      if (value !== null) this.revealedSecrets.set(name, value)
    } catch (error: unknown) {
      this.options.report({ message: describeSettingsFailure({ error, node }) })
    }
    this.render()
  }

  private handleClick({ event }: { readonly event: MouseEvent }): void {
    const target: Element | null = event.target instanceof Element ? event.target : null
    const settingButton: HTMLElement | null = target?.closest<HTMLElement>('[data-setting-action]') ?? null
    const sectionButton: HTMLElement | null = target?.closest<HTMLElement>('[data-settings-action]') ?? null
    const name: string | undefined = settingButton?.closest<HTMLElement>('[data-setting-name]')?.dataset.settingName
    if (settingButton !== null && name !== undefined) this.runSettingAction({ name, action: settingButton.dataset.settingAction as SettingAction })
    else if (sectionButton !== null) this.runSectionAction({ action: sectionButton.dataset.settingsAction as EnvironmentAction })
  }

  private runSettingAction({ name, action }: { readonly name: string; readonly action: SettingAction }): void {
    if (action === 'reveal') {
      void this.toggleReveal({ name })
      return
    }
    this.draft.removeSecret({ name })
    this.revealedSecrets.delete(name)
    this.render()
  }

  private runSectionAction({ action }: { readonly action: EnvironmentAction }): void {
    if (action === 'save') void this.save()
    else this.discard()
  }

  /** Typing updates the draft and the buttons only; the form is not redrawn, so focus and the caret stay. */
  private recordTyping({ event }: { readonly event: Event }): void {
    const field: Element | null = event.target instanceof Element ? event.target : null
    const name: string | undefined = field?.closest<HTMLElement>('[data-setting-name]')?.dataset.settingName
    if (name === undefined || !(field instanceof HTMLInputElement || field instanceof HTMLSelectElement)) return
    this.draft.type({ name, text: field.value })
    this.updateActions()
  }

  private render(): void {
    const view: SloSettingsView | null = this.view
    this.fileElement.textContent = view === null ? '' : `Saved in ${view.settingsFile}`
    this.groupsElement.replaceChildren(...(view === null ? [] : this.buildGroups({ view })))
    this.updateActions()
  }

  private updateActions(): void {
    const hasChanges: boolean = this.view !== null && this.draft.changesAgainst({ view: this.view }).length > 0
    this.saveButton.disabled = this.isSaving || !hasChanges
    this.discardButton.disabled = this.isSaving || !hasChanges
  }

  /** One fieldset per group, in the order the catalog first names each group. */
  private buildGroups({ view }: { readonly view: SloSettingsView }): HTMLElement[] {
    const groups: Map<string, SloSetting[]> = new Map()
    for (const setting of view.settings) groups.set(setting.group, [...(groups.get(setting.group) ?? []), setting])
    return [...groups].map(
      ([group, settings]: [string, SloSetting[]]): HTMLElement =>
        buildElement({
          tagName: 'fieldset',
          className: 'settings-group',
          children: [buildElement({ tagName: 'legend', text: group }), ...settings.map((setting: SloSetting) => this.buildRow({ setting }))]
        })
    )
  }

  private buildRow({ setting }: { readonly setting: SloSetting }): HTMLElement {
    const field: SettingField = FIELD_BUILDERS[setting.kind]({ setting })
    field.value = this.revealedSecrets.get(setting.name) ?? this.draft.textOf({ setting })
    if (setting.isSecret) this.dressSecretField({ setting, field })
    return buildElement({
      tagName: 'div',
      className: 'setting-row',
      attributes: { 'data-setting-name': setting.name },
      children: [
        buildElement({
          tagName: 'label',
          className: 'setting-row__label',
          attributes: { for: field.id },
          children: [setting.label, buildElement({ tagName: 'code', className: 'setting-row__name', text: setting.name })]
        }),
        buildElement({ tagName: 'div', className: 'setting-row__control', children: [field, ...this.buildSecretButtons({ setting })] }),
        buildElement({ tagName: 'p', className: 'setting-row__help', text: helpTextOf({ setting }) }),
        ...this.buildEnvironmentNote({ setting })
      ]
    })
  }

  /** A secret is a password field until Show; its placeholder says whether one is saved. */
  private dressSecretField({ setting, field }: { readonly setting: SloSetting; readonly field: SettingField }): void {
    if (!(field instanceof HTMLInputElement)) return
    field.type = this.revealedSecrets.has(setting.name) ? 'text' : 'password'
    field.autocomplete = 'off'
    field.placeholder = this.draft.isSecretRemoved({ name: setting.name }) ? 'Removed when you save' : setting.hasSavedValue ? 'Saved (hidden)' : 'Not set'
  }

  private buildSecretButtons({ setting }: { readonly setting: SloSetting }): HTMLElement[] {
    if (!setting.isSecret || !setting.hasSavedValue) return []
    const isRevealed: boolean = this.revealedSecrets.has(setting.name)
    return [
      buildElement({
        tagName: 'button',
        className: 'btn btn--ghost',
        text: isRevealed ? 'Hide' : 'Show',
        attributes: { type: 'button', 'data-setting-action': 'reveal', 'aria-pressed': String(isRevealed) }
      }),
      buildElement({ tagName: 'button', className: 'btn btn--ghost', text: 'Remove', attributes: { type: 'button', 'data-setting-action': 'remove' } })
    ]
  }

  private buildEnvironmentNote({ setting }: { readonly setting: SloSetting }): HTMLElement[] {
    if (!setting.isSetByEnvironment) return []
    const where: string = `Set by the environment of Slo on ${this.node?.label ?? 'this node'}`
    const text: string = setting.environmentValue === null ? `${where}; it wins over a saved value.` : `${where}: ${setting.environmentValue}. It wins over a saved value.`
    return [buildElement({ tagName: 'p', className: 'setting-row__note', text })]
  }
}

function buildTextField({ setting, inputMode }: { readonly setting: SloSetting; readonly inputMode: string }): HTMLInputElement {
  return buildElement({
    tagName: 'input',
    className: 'setting-row__field',
    attributes: { id: fieldIdOf({ setting }), type: 'text', inputmode: inputMode, spellcheck: 'false', placeholder: setting.defaultHint }
  })
}

function buildSelectField({ setting, options }: { readonly setting: SloSetting; readonly options: readonly [string, string][] }): HTMLSelectElement {
  const defaultLabel: string = setting.defaultHint === '' ? 'Default' : `Default (${setting.defaultHint})`
  return buildElement({
    tagName: 'select',
    className: 'setting-row__field',
    attributes: { id: fieldIdOf({ setting }) },
    children: [['', defaultLabel] as const, ...options].map(([value, label]) => buildElement({ tagName: 'option', text: label, attributes: { value } }))
  })
}

function buildActionButton({ action, label, className }: { readonly action: EnvironmentAction; readonly label: string; readonly className: string }): HTMLButtonElement {
  return buildElement({ tagName: 'button', className, text: label, attributes: { type: 'button', 'data-settings-action': action } })
}

function fieldIdOf({ setting }: { readonly setting: SloSetting }): string {
  return `setting-${setting.name}`
}

function helpTextOf({ setting }: { readonly setting: SloSetting }): string {
  return setting.defaultHint === '' ? setting.description : `${setting.description} Default: ${setting.defaultHint}.`
}
