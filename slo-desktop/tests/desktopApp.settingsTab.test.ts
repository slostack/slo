// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { DesktopBridgeError } from '../src/shared/contract'
import { FakeCodeEditorEngine } from './fixtures/fakeCodeEditorEngine'
import { createScriptedBridge, mountDesktopApp, type MountedDesktopApp, type ScriptedDesktopBridge } from './fixtures/scriptedDesktopBridge'

// Monaco does not run under jsdom; the skill editor draws files with the jsdom stand-in instead.
vi.mock('../src/renderer/src/editor/monaco/monacoEngine', async () => ({
  MonacoEngine: (await import('./fixtures/fakeCodeEditorEngine')).FakeCodeEditorEngine
}))

/**
 * 114.b.S journeys: the sidebar opens the Settings page; the Environment section saves the node's settings with the
 * revision it read and keeps secrets hidden until Show; the User skills section lists, creates, reads (Markdown)
 * and edits skills in the 114 editor. The renderer runs for real; the scripted bridge is the process boundary.
 */

const SECRET_VALUE: string = 'test-secret-value-91c4'
const REVIEW_SKILL: string = '---\nname: review\ndescription: Review code before merge.\n---\n\n# Review\n\n## Guidance\n\n- Read the **whole** diff.\n'

let mounted: MountedDesktopApp | null = null

afterEach(() => {
  mounted?.dispose()
  mounted = null
})

function mount(): ScriptedDesktopBridge {
  const scripted: ScriptedDesktopBridge = createScriptedBridge({ sessions: [] })
  mounted = mountDesktopApp({ bridge: scripted.bridge })
  return scripted
}

function root(): HTMLElement {
  return mounted!.root
}

function click({ selector }: { readonly selector: string }): void {
  const element: HTMLElement | null = root().querySelector<HTMLElement>(selector)
  if (element === null) throw new Error(`Nothing matches ${selector}`)
  element.click()
}

function typeInto({ selector, text }: { readonly selector: string; readonly text: string }): void {
  const input: HTMLInputElement | null = root().querySelector<HTMLInputElement>(selector)
  if (input === null) throw new Error(`No input matches ${selector}`)
  input.value = text
  input.dispatchEvent(new Event('input', { bubbles: true }))
}

function settingInput({ name }: { readonly name: string }): HTMLInputElement {
  const input: HTMLInputElement | null = root().querySelector<HTMLInputElement>(`[data-setting-name="${name}"] input, [data-setting-name="${name}"] select`)
  if (input === null) throw new Error(`No field for ${name}`)
  return input
}

function statusText(): string {
  return root().querySelector('.settings-status')?.textContent ?? ''
}

/** Opens Settings from the sidebar footer (on Environment), then shows the named section when it is another one. */
async function openSettings({ section = 'environment' }: { readonly section?: 'environment' | 'user_skills' } = {}): Promise<void> {
  click({ selector: '.side-foot button[data-control="settings"]' })
  await vi.waitFor(() => expect(root().querySelector<HTMLElement>('.settings-view')?.hidden).toBe(false))
  if (section !== 'environment') click({ selector: `button[data-settings-section="${section}"]` })
}

describe('Settings: Environment (114.b.S)', () => {
  it('saves an edited folder with the revision it read and says when it applies', async () => {
    const scripted: ScriptedDesktopBridge = mount()

    await openSettings()
    await vi.waitFor(() => expect(settingInput({ name: 'SLO_KB_DIR' }).placeholder).toBe('$SLO_HOME/KnowledgeBase/KB'))
    typeInto({ selector: '[data-setting-name="SLO_KB_DIR"] input', text: '/kb/desk' })
    click({ selector: '[data-settings-action="save"]' })

    await vi.waitFor(() => expect(statusText()).toBe('Saved. Slo processes started on this node from now on use these values.'))
    expect(scripted.callsTo('saveSloSettings').map((call) => call.input)).toEqual([
      { nodeId: 'local', revision: null, changes: [{ name: 'SLO_KB_DIR', value: '/kb/desk' }] }
    ])
    expect(settingInput({ name: 'SLO_KB_DIR' }).value).toBe('/kb/desk')
    expect(root().querySelector<HTMLButtonElement>('[data-settings-action="save"]')?.disabled).toBe(true)
  })

  it('keeps a saved secret out of the page until Show, then shows it', async () => {
    const scripted: ScriptedDesktopBridge = mount()
    await scripted.bridge.saveSloSettings({ revision: null, changes: [{ name: 'SLO_OPENROUTER_API_KEY', value: SECRET_VALUE }] })

    await openSettings()
    await vi.waitFor(() => expect(settingInput({ name: 'SLO_OPENROUTER_API_KEY' }).placeholder).toBe('Saved (hidden)'))
    expect(settingInput({ name: 'SLO_OPENROUTER_API_KEY' }).type).toBe('password')
    expect(root().innerHTML).not.toContain(SECRET_VALUE)
    click({ selector: '[data-setting-name="SLO_OPENROUTER_API_KEY"] [data-setting-action="reveal"]' })

    await vi.waitFor(() => expect(settingInput({ name: 'SLO_OPENROUTER_API_KEY' }).value).toBe(SECRET_VALUE))
    expect(settingInput({ name: 'SLO_OPENROUTER_API_KEY' }).type).toBe('text')
    expect(scripted.callsTo('revealSloSetting').map((call) => call.input)).toEqual([{ nodeId: 'local', name: 'SLO_OPENROUTER_API_KEY' }])
    click({ selector: '[data-setting-name="SLO_OPENROUTER_API_KEY"] [data-setting-action="reveal"]' })
    expect(settingInput({ name: 'SLO_OPENROUTER_API_KEY' }).value).toBe('')
    expect(settingInput({ name: 'SLO_OPENROUTER_API_KEY' }).type).toBe('password')
  })

  it('reloads after a conflicting change on the node and keeps the user’s edit for a second save', async () => {
    const scripted: ScriptedDesktopBridge = mount()
    await openSettings()
    await vi.waitFor(() => expect(settingInput({ name: 'SLO_KB_DIR' })).toBeDefined())
    await scripted.bridge.saveSloSettings({ revision: null, changes: [{ name: 'SLO_LOG_LEVEL', value: 'DEBUG' }] })
    typeInto({ selector: '[data-setting-name="SLO_KB_DIR"] input', text: '/kb/mine' })

    click({ selector: '[data-settings-action="save"]' })
    await vi.waitFor(() => expect(statusText()).toBe('Settings changed on this node since they were read. They were reloaded.'))
    expect(settingInput({ name: 'SLO_LOG_LEVEL' }).value).toBe('DEBUG')
    expect(settingInput({ name: 'SLO_KB_DIR' }).value).toBe('/kb/mine')
    click({ selector: '[data-settings-action="save"]' })

    await vi.waitFor(() => expect(scripted.script.sloSettings.settings.find((setting) => setting.name === 'SLO_KB_DIR')?.savedValue).toBe('/kb/mine'))
  })

  it('tells the user when the node’s Slo is too old for settings', async () => {
    const scripted: ScriptedDesktopBridge = mount()
    scripted.script.readSloSettings = async () => {
      throw new DesktopBridgeError({ code: 'unknown_operation', message: 'This helper does not serve that operation.' })
    }

    await openSettings()

    await vi.waitFor(() => expect(statusText()).toBe('The Slo on Local is too old for settings. Update Slo there to use them.'))
  })
})

describe('Settings: User skills (114.b.S)', () => {
  it('lists skills and reads one as Markdown', async () => {
    const scripted: ScriptedDesktopBridge = mount()
    scripted.script.userSkillFiles = { 'review/SKILL.md': REVIEW_SKILL }

    await openSettings({ section: 'user_skills' })
    await vi.waitFor(() => expect(root().querySelector('[data-skill-path="review/SKILL.md"]')?.textContent).toContain('Review code before merge.'))
    click({ selector: '[data-skill-path="review/SKILL.md"]' })

    await vi.waitFor(() => expect(root().querySelector('.skill-reader .md h1')?.textContent).toBe('Review'))
    expect(root().querySelector('.skill-reader .md strong')?.textContent).toBe('whole')
    expect(root().querySelector('.skill-front-matter')?.textContent).toContain('Review code before merge.')
  })

  it('creates a skill, edits it in the editor, saves with the version it read, and reads the edit back', async () => {
    const scripted: ScriptedDesktopBridge = mount()
    await openSettings({ section: 'user_skills' })
    await vi.waitFor(() => expect(root().querySelector('[data-skills-action="new"]')).not.toBeNull())

    click({ selector: '[data-skills-action="new"]' })
    typeInto({ selector: 'input[name="skill-slug"]', text: 'team-pr' })
    typeInto({ selector: 'input[name="skill-description"]', text: 'Write PR descriptions.' })
    click({ selector: '[data-skills-action="create"]' })

    await vi.waitFor(() => expect(root().querySelector('.settings-view .editor-panel pre[data-document-id]')).not.toBeNull())
    const view: HTMLElement = root().querySelector<HTMLElement>('.settings-view .editor-panel pre[data-document-id]')!
    const documentId: string = view.dataset.documentId!
    expect(scripted.callsTo('createUserSkill').map((call) => call.input)).toEqual([{ nodeId: 'local', slug: 'team-pr', description: 'Write PR descriptions.' }])
    FakeCodeEditorEngine.latest!.typeText({ documentId, text: `${scripted.script.userSkillFiles['team-pr/SKILL.md']}\n- Link the issue.\n` })
    FakeCodeEditorEngine.latest!.requestSave({ documentId })

    await vi.waitFor(() => expect(scripted.script.userSkillFiles['team-pr/SKILL.md']).toContain('- Link the issue.'))
    expect(scripted.callsTo('writeUserSkillFile')[0].input).toMatchObject({ nodeId: 'local', path: 'team-pr/SKILL.md', precondition: 'version_matches' })
    click({ selector: '[data-skill-mode="read"]' })
    await vi.waitFor(() => expect(root().querySelector('.skill-reader .md li')?.textContent).toBe('Link the issue.'))
  })

  it('shows the helper’s refusal when the slug exists', async () => {
    const scripted: ScriptedDesktopBridge = mount()
    scripted.script.userSkillFiles = { 'review/SKILL.md': REVIEW_SKILL }
    await openSettings({ section: 'user_skills' })
    await vi.waitFor(() => expect(root().querySelector('[data-skill-path="review/SKILL.md"]')).not.toBeNull())

    click({ selector: '[data-skills-action="new"]' })
    typeInto({ selector: 'input[name="skill-slug"]', text: 'review' })
    typeInto({ selector: 'input[name="skill-description"]', text: 'Again.' })
    click({ selector: '[data-skills-action="create"]' })

    await vi.waitFor(() => expect(statusText()).toBe('A skill named review already exists.'))
    expect(scripted.script.userSkillFiles['review/SKILL.md']).toBe(REVIEW_SKILL)
  })
})

describe('Settings: SLO.md tabs (114.b.S2)', () => {
  async function openInstructions(): Promise<void> {
    await openSettings()
    click({ selector: '[data-settings-section="slo_instructions"]' })
    await vi.waitFor(() => expect(root().querySelector<HTMLElement>('.instructions-section')?.hidden).toBe(false))
  }

  function selectedTab(): string | null {
    return root().querySelector<HTMLElement>('[role="tab"][aria-selected="true"]')?.dataset.instructionPath ?? null
  }

  it('reads the node’s SLO.md as Markdown and says how Slo reads it', async () => {
    const scripted: ScriptedDesktopBridge = mount()
    scripted.script.sloInstructionFiles = { 'SLO.md': '# House rules\n\n- Keep changes **small**.\n' }

    await openInstructions()

    await vi.waitFor(() => expect(root().querySelector('.instruction-reader .md h1')?.textContent).toBe('House rules'))
    expect(root().querySelector('.instruction-reader .md strong')?.textContent).toBe('small')
    expect(selectedTab()).toBe('SLO.md')
    expect(root().querySelector('.instructions-caption')?.textContent).toContain('/home/me/.slo/SLO.md')
    expect(scripted.callsTo('readSloInstructionFile').map((call) => call.input)).toEqual([{ nodeId: 'local', path: 'SLO.md' }])
  })

  it('creates the always-follow file on Edit, then saves the edit with the version it read', async () => {
    const scripted: ScriptedDesktopBridge = mount()
    await openInstructions()
    await vi.waitFor(() => expect(root().querySelector('[data-instruction-path="ALWAYS_FOLLOW.md"]')).not.toBeNull())
    click({ selector: '[data-instruction-path="ALWAYS_FOLLOW.md"]' })
    await vi.waitFor(() => expect(root().querySelector('.instruction-reader')?.textContent).toBe('No ALWAYS_FOLLOW.md yet. Choose Edit to write one.'))
    expect(selectedTab()).toBe('ALWAYS_FOLLOW.md')

    click({ selector: '[data-instruction-mode="edit"]' })
    await vi.waitFor(() => expect(root().querySelector('.instructions-section .editor-panel pre[data-document-id]')).not.toBeNull())
    const documentId: string = root().querySelector<HTMLElement>('.instructions-section .editor-panel pre[data-document-id]')!.dataset.documentId!
    FakeCodeEditorEngine.latest!.typeText({ documentId, text: 'Never push without running the tests.\n' })
    FakeCodeEditorEngine.latest!.requestSave({ documentId })

    await vi.waitFor(() => expect(scripted.script.sloInstructionFiles['ALWAYS_FOLLOW.md']).toBe('Never push without running the tests.\n'))
    expect(scripted.callsTo('writeSloInstructionFile').map((call) => call.input)).toMatchObject([
      { nodeId: 'local', path: 'ALWAYS_FOLLOW.md', text: '', precondition: 'must_not_exist' },
      { nodeId: 'local', path: 'ALWAYS_FOLLOW.md', precondition: 'version_matches' }
    ])
    click({ selector: '[data-instruction-mode="read"]' })
    await vi.waitFor(() => expect(root().querySelector('.instruction-reader .md p')?.textContent).toBe('Never push without running the tests.'))
  })

  it('tells the user when the node’s Slo is too old for the SLO.md tabs', async () => {
    const scripted: ScriptedDesktopBridge = mount()
    scripted.script.listSloInstructions = async () => {
      throw new DesktopBridgeError({ code: 'unknown_operation', message: 'This helper does not serve that operation.' })
    }

    await openInstructions()

    await vi.waitFor(() => expect(statusText()).toBe('The Slo on Local is too old for settings. Update Slo there to use them.'))
  })
})
