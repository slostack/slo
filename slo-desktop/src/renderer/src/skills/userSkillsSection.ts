import type { NodeId, SettingsBridge, UserSkillCreated, UserSkillList, UserSkillSummary } from '../../../shared/contract'
import { buildElement } from '../dom/buildElement'
import type { OpenInEditorOutcome } from '../editor/editorIntent'
import { NodeFileEditor } from '../settings/nodeFileEditor'
import { describeSettingsFailure, type ReportStatus, type SettingsNode, type SettingsSection } from '../settings/settingsSection'
import { renderSkillDocument } from './skillReader'
import { UserSkillSource } from './userSkillSource'

/** How the selected skill is shown: the Markdown reader, or the 114 editor. */
type SkillMode = 'read' | 'edit'

type SkillsAction = 'new' | 'create' | 'cancel'

export interface UserSkillsSectionOptions {
  readonly bridge: SettingsBridge
  readonly report: ReportStatus
  /** Whether the Settings page shows this section now (the skill editor checks the disk only then). */
  readonly isVisible: () => boolean
}

/**
 * The User skills section of the Settings page (114.b.S): the node's skills by name and description, a form for a
 * new skill, and the selected skill in a Markdown reader or the 114 editor.
 *
 * Tell, don't ask: the section tells the bridge to list, create and read, and tells the {@link NodeFileEditor} to open a
 * skill; saving, conflicts and reloads are the editor's.
 */
export class UserSkillsSection implements SettingsSection {
  readonly element: HTMLElement
  private readonly options: UserSkillsSectionOptions
  private readonly editor: NodeFileEditor
  private readonly folderElement: HTMLElement = buildElement({ tagName: 'p', className: 'skills-folder' })
  private readonly listElement: HTMLElement = buildElement({ tagName: 'ul', className: 'skill-list', attributes: { 'aria-label': 'User skills' } })
  private readonly createForm: HTMLFormElement = buildCreateForm()
  private readonly titleElement: HTMLElement = buildElement({ tagName: 'h3', className: 'skill-detail__title' })
  private readonly modeBar: HTMLElement = buildModeBar()
  private readonly readerSlot: HTMLElement = buildElement({ tagName: 'div', className: 'skill-detail__reader' })
  private node: SettingsNode | null = null
  private list: UserSkillList | null = null
  private selected: UserSkillSummary | null = null
  private mode: SkillMode = 'read'
  /** Numbers each reader draw, so a slow read never replaces a newer one. */
  private latestReaderDraw: number = 0

  constructor(options: UserSkillsSectionOptions) {
    this.options = options
    this.editor = new NodeFileEditor({
      sourceOf: ({ nodeId }: { readonly nodeId: NodeId }): UserSkillSource => new UserSkillSource({ bridge: options.bridge, nodeId }),
      isVisible: options.isVisible,
      showNotice: options.report
    })
    this.element = buildElement({
      tagName: 'section',
      className: 'skills-section',
      attributes: { 'aria-label': 'User skills' },
      children: [
        buildElement({
          tagName: 'div',
          className: 'skills-browser',
          children: [
            buildElement({
              tagName: 'div',
              className: 'skills-browser__head',
              children: [
                buildElement({ tagName: 'h2', className: 'settings-heading', text: 'User skills' }),
                buildElement({ tagName: 'button', className: 'btn', text: 'New skill', attributes: { type: 'button', 'data-skills-action': 'new' } })
              ]
            }),
            this.folderElement,
            this.createForm,
            this.listElement
          ]
        }),
        buildElement({
          tagName: 'div',
          className: 'skill-detail',
          children: [
            buildElement({ tagName: 'div', className: 'skill-detail__head', children: [this.titleElement, this.modeBar] }),
            this.readerSlot,
            this.editor.element
          ]
        })
      ]
    })
    this.element.addEventListener('click', (event: MouseEvent): void => this.handleClick({ event }))
    this.createForm.addEventListener('submit', (event: SubmitEvent): void => {
      event.preventDefault()
      void this.createSkill()
    })
    this.renderDetail()
  }

  async showNode({ node }: { readonly node: SettingsNode }): Promise<void> {
    if (this.node?.nodeId !== node.nodeId) {
      this.selected = null
      this.editor.hide()
    }
    this.node = node
    await this.loadList()
  }

  dispose(): void {
    this.editor.dispose()
  }

  private handleClick({ event }: { readonly event: MouseEvent }): void {
    const target: Element | null = event.target instanceof Element ? event.target : null
    const skillButton: HTMLElement | null = target?.closest<HTMLElement>('[data-skill-path]') ?? null
    const modeButton: HTMLElement | null = target?.closest<HTMLElement>('[data-skill-mode]') ?? null
    const actionButton: HTMLElement | null = target?.closest<HTMLElement>('[data-skills-action]') ?? null
    if (skillButton !== null) void this.selectSkill({ path: skillButton.dataset.skillPath ?? '', mode: 'read' })
    else if (modeButton !== null) void this.showMode({ mode: modeButton.dataset.skillMode === 'edit' ? 'edit' : 'read' })
    else if (actionButton !== null) this.runAction({ action: actionButton.dataset.skillsAction as SkillsAction })
  }

  private runAction({ action }: { readonly action: SkillsAction }): void {
    if (action === 'new') this.showCreateForm({ isShown: true })
    else if (action === 'cancel') this.showCreateForm({ isShown: false })
    else void this.createSkill()
  }

  /** Reads the node's skill list and redraws it; a failure keeps the old list and reports. */
  private async loadList(): Promise<void> {
    const node: SettingsNode | null = this.node
    if (node === null) return
    try {
      this.list = await this.options.bridge.listUserSkills({ nodeId: node.nodeId })
    } catch (error: unknown) {
      this.options.report({ message: describeSettingsFailure({ error, node }) })
      return
    }
    this.renderList()
  }

  private async selectSkill({ path, mode }: { readonly path: string; readonly mode: SkillMode }): Promise<void> {
    this.selected = this.list?.skills.find((skill: UserSkillSummary) => skill.path === path) ?? null
    this.renderList()
    await this.showMode({ mode })
  }

  /** Shows the selected skill in the reader (the editor's buffer when it is open there) or in the editor. */
  private async showMode({ mode }: { readonly mode: SkillMode }): Promise<void> {
    this.mode = mode
    this.renderDetail()
    const node: SettingsNode | null = this.node
    const skill: UserSkillSummary | null = this.selected
    if (node === null || skill === null || this.list === null) return
    if (mode === 'edit') await this.openInEditor({ node, folder: this.list.folder, skill })
    else await this.drawReader({ node, skill })
  }

  private async openInEditor({ node, folder, skill }: { readonly node: SettingsNode; readonly folder: string; readonly skill: UserSkillSummary }): Promise<void> {
    const outcome: OpenInEditorOutcome = await this.editor.open({ node, folder, path: skill.path })
    if (outcome.kind !== 'opened') this.options.report({ message: outcome.message })
  }

  private async drawReader({ node, skill }: { readonly node: SettingsNode; readonly skill: UserSkillSummary }): Promise<void> {
    const draw: number = ++this.latestReaderDraw
    let text: string
    try {
      text = this.editor.bufferText({ nodeId: node.nodeId, path: skill.path }) ?? (await this.options.bridge.readUserSkillFile({ nodeId: node.nodeId, path: skill.path })).text
    } catch (error: unknown) {
      this.options.report({ message: describeSettingsFailure({ error, node }) })
      return
    }
    if (draw === this.latestReaderDraw && this.mode === 'read') this.readerSlot.replaceChildren(renderSkillDocument({ text }))
  }

  /** Creates the skill from the form, then lists it and opens it in the editor: the template is meant to be edited. */
  private async createSkill(): Promise<void> {
    const node: SettingsNode | null = this.node
    if (node === null) return
    const fields: { readonly slug: string; readonly description: string } = createFormFieldsOf({ form: this.createForm })
    let created: UserSkillCreated
    try {
      created = await this.options.bridge.createUserSkill({ nodeId: node.nodeId, ...fields })
    } catch (error: unknown) {
      this.options.report({ message: describeSettingsFailure({ error, node }) })
      return
    }
    this.createForm.reset()
    this.showCreateForm({ isShown: false })
    this.options.report({ message: `Created ${fields.slug}. Sessions started from now on can use it.` })
    await this.loadList()
    await this.selectSkill({ path: created.path, mode: 'edit' })
  }

  private showCreateForm({ isShown }: { readonly isShown: boolean }): void {
    this.createForm.hidden = !isShown
    if (isShown) this.createForm.querySelector<HTMLInputElement>('input[name="skill-slug"]')?.focus()
  }

  private renderList(): void {
    const skills: readonly UserSkillSummary[] = this.list?.skills ?? []
    this.folderElement.textContent = this.list === null ? '' : `Stored in ${this.list.folder}${this.list.truncated ? ' (showing the first 500 skills)' : ''}`
    this.listElement.replaceChildren(
      ...(skills.length === 0
        ? [buildElement({ tagName: 'li', className: 'skill-list__empty', text: 'No user skills yet.' })]
        : skills.map((skill: UserSkillSummary): HTMLElement => buildSkillItem({ skill, isSelected: skill.path === this.selected?.path })))
    )
  }

  private renderDetail(): void {
    const hasSkill: boolean = this.selected !== null
    this.titleElement.textContent = this.selected?.name ?? 'Choose a skill to read or edit it.'
    this.modeBar.hidden = !hasSkill
    for (const button of this.modeBar.querySelectorAll<HTMLButtonElement>('[data-skill-mode]')) {
      button.setAttribute('aria-pressed', String(button.dataset.skillMode === this.mode))
    }
    this.readerSlot.hidden = !hasSkill || this.mode !== 'read'
    if (this.mode === 'read' || !hasSkill) this.editor.hide()
    if (!hasSkill) this.readerSlot.replaceChildren()
  }
}

function buildSkillItem({ skill, isSelected }: { readonly skill: UserSkillSummary; readonly isSelected: boolean }): HTMLElement {
  return buildElement({
    tagName: 'li',
    children: [
      buildElement({
        tagName: 'button',
        className: isSelected ? 'skill-item is-selected' : 'skill-item',
        attributes: { type: 'button', 'data-skill-path': skill.path, 'aria-current': String(isSelected) },
        children: [
          buildElement({ tagName: 'span', className: 'skill-item__name', text: skill.name }),
          buildElement({ tagName: 'span', className: 'skill-item__description', text: skill.description })
        ]
      })
    ]
  })
}

function buildModeBar(): HTMLElement {
  return buildElement({
    tagName: 'div',
    className: 'skill-detail__modes',
    attributes: { role: 'group', 'aria-label': 'Show the skill as' },
    children: [
      buildElement({ tagName: 'button', className: 'btn', text: 'Read', attributes: { type: 'button', 'data-skill-mode': 'read' } }),
      buildElement({ tagName: 'button', className: 'btn', text: 'Edit', attributes: { type: 'button', 'data-skill-mode': 'edit' } })
    ]
  })
}

function buildCreateForm(): HTMLFormElement {
  const form: HTMLFormElement = buildElement({
    tagName: 'form',
    className: 'skill-create',
    attributes: { 'aria-label': 'New skill' },
    children: [
      buildLabelledInput({ name: 'skill-slug', label: 'Name (kebab-case)', placeholder: 'team-pr-descriptions', maxLength: 64 }),
      buildLabelledInput({ name: 'skill-description', label: 'Description', placeholder: 'What the skill does, in one line.', maxLength: 300 }),
      buildElement({
        tagName: 'div',
        className: 'skill-create__actions',
        children: [
          buildElement({ tagName: 'button', className: 'btn btn--primary', text: 'Create', attributes: { type: 'button', 'data-skills-action': 'create' } }),
          buildElement({ tagName: 'button', className: 'btn btn--ghost', text: 'Cancel', attributes: { type: 'button', 'data-skills-action': 'cancel' } })
        ]
      })
    ]
  })
  form.hidden = true
  return form
}

function buildLabelledInput({
  name,
  label,
  placeholder,
  maxLength
}: {
  readonly name: string
  readonly label: string
  readonly placeholder: string
  readonly maxLength: number
}): HTMLElement {
  return buildElement({
    tagName: 'label',
    className: 'skill-create__field',
    children: [
      label,
      buildElement({ tagName: 'input', attributes: { name, type: 'text', placeholder, maxlength: String(maxLength), autocomplete: 'off', spellcheck: 'false' } })
    ]
  })
}

function createFormFieldsOf({ form }: { readonly form: HTMLFormElement }): { readonly slug: string; readonly description: string } {
  const valueOf = (name: string): string => form.querySelector<HTMLInputElement>(`input[name="${name}"]`)?.value.trim() ?? ''
  return { slug: valueOf('skill-slug'), description: valueOf('skill-description') }
}
