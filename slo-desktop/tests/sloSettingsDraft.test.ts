import { describe, expect, it } from 'vitest'
import type { SloSetting, SloSettingsView } from '../src/shared/contract'
import { SloSettingsDraft } from '../src/renderer/src/settings/sloSettingsDraft'

/** 114.b.S: what a save sends is decided against the view at save time, so a draft survives a conflict reload. */

/** A row built here: the scripted bridge fixture imports the DOM app and cannot load in this node test. */
function buildSloSetting(input: Partial<SloSetting> & { readonly name: string }): SloSetting {
  return {
    label: input.name,
    group: 'Folders',
    description: '',
    kind: 'text',
    choices: [],
    defaultHint: '',
    isSecret: false,
    savedValue: null,
    hasSavedValue: false,
    environmentValue: null,
    isSetByEnvironment: false,
    ...input
  }
}

const VIEW: SloSettingsView = {
  settingsFile: '/home/me/.slo/settings.json',
  revision: null,
  settings: [
    buildSloSetting({ name: 'SLO_KB_DIR', kind: 'path', savedValue: '/kb', hasSavedValue: true }),
    buildSloSetting({ name: 'SLO_LOG_LEVEL', kind: 'choice', choices: ['DEBUG', 'INFO'] }),
    buildSloSetting({ name: 'SLO_OPENROUTER_API_KEY', kind: 'secret', isSecret: true, hasSavedValue: true })
  ]
}

describe('SloSettingsDraft', () => {
  it('sends nothing when the typed text equals the saved value', () => {
    const draft: SloSettingsDraft = new SloSettingsDraft()

    draft.type({ name: 'SLO_KB_DIR', text: '/kb' })

    expect(draft.changesAgainst({ view: VIEW })).toEqual([])
  })

  it('sends null when a saved value is emptied, and the new text otherwise', () => {
    const draft: SloSettingsDraft = new SloSettingsDraft()

    draft.type({ name: 'SLO_KB_DIR', text: '' })
    draft.type({ name: 'SLO_LOG_LEVEL', text: 'DEBUG' })

    expect(draft.changesAgainst({ view: VIEW })).toEqual([
      { name: 'SLO_KB_DIR', value: null },
      { name: 'SLO_LOG_LEVEL', value: 'DEBUG' }
    ])
  })

  it('keeps a saved secret when its field is empty, replaces it when typed, removes it on Remove', () => {
    const kept: SloSettingsDraft = new SloSettingsDraft()
    const replaced: SloSettingsDraft = new SloSettingsDraft()
    const removed: SloSettingsDraft = new SloSettingsDraft()

    kept.type({ name: 'SLO_OPENROUTER_API_KEY', text: '' })
    replaced.type({ name: 'SLO_OPENROUTER_API_KEY', text: 'new-value' })
    removed.removeSecret({ name: 'SLO_OPENROUTER_API_KEY' })

    expect(kept.changesAgainst({ view: VIEW })).toEqual([])
    expect(replaced.changesAgainst({ view: VIEW })).toEqual([{ name: 'SLO_OPENROUTER_API_KEY', value: 'new-value' }])
    expect(removed.changesAgainst({ view: VIEW })).toEqual([{ name: 'SLO_OPENROUTER_API_KEY', value: null }])
    expect(removed.isSecretRemoved({ name: 'SLO_OPENROUTER_API_KEY' })).toBe(true)
  })

  it('shows typed text over the saved value and never a secret', () => {
    const draft: SloSettingsDraft = new SloSettingsDraft()
    draft.type({ name: 'SLO_LOG_LEVEL', text: 'INFO' })

    expect(draft.textOf({ setting: VIEW.settings[0] })).toBe('/kb')
    expect(draft.textOf({ setting: VIEW.settings[1] })).toBe('INFO')
    expect(draft.textOf({ setting: VIEW.settings[2] })).toBe('')
  })
})
