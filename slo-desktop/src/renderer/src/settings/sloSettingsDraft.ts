import type { SloSetting, SloSettingChange, SloSettingsView } from '../../../shared/contract'

/**
 * What the user typed on the Environment section and has not saved (114.b.S). Pure: no DOM, no bridge.
 *
 * Text is kept as typed, per setting, and turned into changes against the view at save time, so a draft survives a
 * conflict reload and is compared with the new saved values. A secret field starts empty: empty means "keep the saved
 * secret", typed text replaces it, and {@link removeSecret} removes it.
 */
export class SloSettingsDraft {
  private readonly typedTexts: Map<string, string> = new Map()
  private readonly removedSecretNames: Set<string> = new Set()

  /** The user typed in a field (or chose an option). */
  type({ name, text }: { readonly name: string; readonly text: string }): void {
    this.typedTexts.set(name, text)
    this.removedSecretNames.delete(name)
  }

  /** The user asked to remove a saved secret. Typed text for it is dropped. */
  removeSecret({ name }: { readonly name: string }): void {
    this.typedTexts.delete(name)
    this.removedSecretNames.add(name)
  }

  /** The text a field shows: what the user typed, else the saved value ('' for a secret or nothing saved). */
  textOf({ setting }: { readonly setting: SloSetting }): string {
    return this.typedTexts.get(setting.name) ?? setting.savedValue ?? ''
  }

  /** Whether the user asked to remove this secret and has not saved yet. */
  isSecretRemoved({ name }: { readonly name: string }): boolean {
    return this.removedSecretNames.has(name)
  }

  /**
   * The changes a save sends: every field whose text differs from the saved value. Empty text removes a value; an empty
   * secret field keeps its secret.
   *
   * @returns {SloSettingChange[]} One change per changed setting, in the view's order.
   */
  changesAgainst({ view }: { readonly view: SloSettingsView }): SloSettingChange[] {
    return view.settings.flatMap((setting: SloSetting): SloSettingChange[] => {
      const change: SloSettingChange | null = setting.isSecret ? this.secretChangeOf({ setting }) : this.valueChangeOf({ setting })
      return change === null ? [] : [change]
    })
  }

  /** Forgets every edit (after a save, a Discard, or another node). */
  clear(): void {
    this.typedTexts.clear()
    this.removedSecretNames.clear()
  }

  private valueChangeOf({ setting }: { readonly setting: SloSetting }): SloSettingChange | null {
    const typed: string | undefined = this.typedTexts.get(setting.name)
    if (typed === undefined) return null
    const value: string | null = typed === '' ? null : typed
    return value === setting.savedValue ? null : { name: setting.name, value }
  }

  private secretChangeOf({ setting }: { readonly setting: SloSetting }): SloSettingChange | null {
    if (this.removedSecretNames.has(setting.name)) return setting.hasSavedValue ? { name: setting.name, value: null } : null
    const typed: string = this.typedTexts.get(setting.name) ?? ''
    return typed === '' ? null : { name: setting.name, value: typed }
  }
}
