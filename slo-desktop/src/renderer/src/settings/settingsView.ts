import '../styles/settings.css'
import { LOCAL_NODE_ID, type NodeView, type SettingsBridge, type SloDesktopBridge } from '../../../shared/contract'
import { buildElement } from '../dom/buildElement'
import { UserSkillsSection } from '../skills/userSkillsSection'
import { EnvironmentSection } from './environmentSection'
import type { SettingsNode, SettingsSection } from './settingsSection'
import { SloInstructionsSection } from './sloInstructionsSection'

/** The sections of the Settings page, in nav order. */
export type SettingsSectionName = 'environment' | 'slo_instructions' | 'user_skills'

const SECTION_LABELS: Readonly<Record<SettingsSectionName, string>> = {
  environment: 'Environment',
  // 114.b.S2
  slo_instructions: 'SLO.md',
  user_skills: 'User skills'
}
const LOCAL_NODE: SettingsNode = { nodeId: LOCAL_NODE_ID, label: 'Local' }

export interface SettingsViewOptions {
  /** The settings tab's bridge methods, plus the node list for the node picker. */
  readonly bridge: SettingsBridge & Pick<SloDesktopBridge, 'listNodes'>
}

/**
 * The Settings page (114.b.S): a full-window page over the app with a node picker, a section nav (Environment, SLO.md
 * (114.b.S2), User skills) and one status line the sections report to. Settings and skills belong to a node; the picker lists the
 * local node and every connected remote node, and each request goes to that node's one helper.
 *
 * WHO: `DesktopApp` mounts it once; the sidebar's Settings and User skills buttons {@link open} it on a section.
 */
export class SettingsView {
  readonly element: HTMLElement
  private readonly sections: Readonly<Record<SettingsSectionName, SettingsSection>>
  private readonly userSkills: UserSkillsSection
  private readonly sloInstructions: SloInstructionsSection
  private readonly bridge: SettingsViewOptions['bridge']
  private readonly nodePicker: HTMLSelectElement = buildElement({
    tagName: 'select',
    className: 'settings-view__node',
    attributes: { 'data-control': 'settings-node', 'aria-label': 'Node' }
  })
  private readonly navElement: HTMLElement
  private readonly statusElement: HTMLElement = buildElement({ tagName: 'p', className: 'settings-status', attributes: { role: 'status' } })
  private nodes: readonly SettingsNode[] = [LOCAL_NODE]
  private node: SettingsNode = LOCAL_NODE
  private shownSection: SettingsSectionName = 'environment'

  constructor({ bridge }: SettingsViewOptions) {
    this.bridge = bridge
    const report = ({ message }: { readonly message: string }): void => {
      this.statusElement.textContent = message
    }
    this.userSkills = new UserSkillsSection({ bridge, report, isVisible: (): boolean => !this.element.hidden && this.shownSection === 'user_skills' })
    this.sloInstructions = new SloInstructionsSection({
      bridge,
      report,
      isVisible: (): boolean => !this.element.hidden && this.shownSection === 'slo_instructions'
    })
    this.sections = { environment: new EnvironmentSection({ bridge, report }), slo_instructions: this.sloInstructions, user_skills: this.userSkills }
    this.navElement = buildElement({
      tagName: 'nav',
      className: 'settings-view__nav',
      attributes: { 'aria-label': 'Settings sections' },
      children: (Object.keys(SECTION_LABELS) as SettingsSectionName[]).map((section: SettingsSectionName) =>
        buildElement({ tagName: 'button', className: 'settings-nav-item', text: SECTION_LABELS[section], attributes: { type: 'button', 'data-settings-section': section } })
      )
    })
    this.element = buildElement({
      tagName: 'section',
      className: 'settings-view',
      attributes: { 'aria-label': 'Settings' },
      children: [
        buildElement({
          tagName: 'header',
          className: 'settings-view__head',
          children: [
            buildElement({ tagName: 'h1', className: 'settings-view__title', text: 'Settings' }),
            buildElement({ tagName: 'label', className: 'settings-view__node-label', children: ['Node', this.nodePicker] }),
            buildElement({ tagName: 'button', className: 'btn', text: 'Close', attributes: { type: 'button', 'data-settings-action': 'close' } })
          ]
        }),
        buildElement({
          tagName: 'div',
          className: 'settings-view__body',
          children: [
            this.navElement,
            buildElement({
              tagName: 'div',
              className: 'settings-view__content',
              children: [this.statusElement, ...Object.values(this.sections).map((section: SettingsSection) => section.element)]
            })
          ]
        })
      ]
    })
    this.element.hidden = true
    this.element.addEventListener('click', (event: MouseEvent): void => this.handleClick({ event }))
    this.nodePicker.addEventListener('change', (): void => void this.chooseNode({ nodeId: this.nodePicker.value }))
  }

  /** Shows the page on a section, with a fresh node list, and loads that section for the chosen node. */
  async open({ section }: { readonly section: SettingsSectionName }): Promise<void> {
    this.element.hidden = false
    await this.refreshNodes()
    await this.showSection({ section })
  }

  close(): void {
    this.element.hidden = true
  }

  dispose(): void {
    this.userSkills.dispose()
    this.sloInstructions.dispose()
  }

  private handleClick({ event }: { readonly event: MouseEvent }): void {
    const target: Element | null = event.target instanceof Element ? event.target : null
    const sectionButton: HTMLElement | null = target?.closest<HTMLElement>('[data-settings-section]') ?? null
    if (target?.closest('[data-settings-action="close"]') != null) this.close()
    else if (sectionButton !== null) void this.showSection({ section: sectionButton.dataset.settingsSection as SettingsSectionName })
  }

  private async showSection({ section }: { readonly section: SettingsSectionName }): Promise<void> {
    this.shownSection = section
    this.statusElement.textContent = ''
    for (const [name, shown] of Object.entries(this.sections) as [SettingsSectionName, SettingsSection][]) shown.element.hidden = name !== section
    for (const button of this.navElement.querySelectorAll<HTMLElement>('[data-settings-section]')) {
      button.setAttribute('aria-current', String(button.dataset.settingsSection === section))
    }
    await this.sections[section].showNode({ node: this.node })
  }

  private async chooseNode({ nodeId }: { readonly nodeId: string }): Promise<void> {
    this.node = this.nodes.find((node: SettingsNode) => node.nodeId === nodeId) ?? LOCAL_NODE
    await this.showSection({ section: this.shownSection })
  }

  /** The local node and every connected remote node. A node that dropped falls back to the local one. */
  private async refreshNodes(): Promise<void> {
    const views: readonly NodeView[] = await this.bridge.listNodes().catch((): NodeView[] => [])
    const connected: SettingsNode[] = views
      .filter((view: NodeView) => view.nodeId !== LOCAL_NODE_ID && view.state === 'connected')
      .map((view: NodeView): SettingsNode => ({ nodeId: view.nodeId, label: view.label }))
    const local: SettingsNode = { nodeId: LOCAL_NODE_ID, label: views.find((view: NodeView) => view.nodeId === LOCAL_NODE_ID)?.label ?? LOCAL_NODE.label }
    this.nodes = [local, ...connected]
    this.node = this.nodes.find((node: SettingsNode) => node.nodeId === this.node.nodeId) ?? local
    this.nodePicker.replaceChildren(
      ...this.nodes.map((node: SettingsNode) => buildElement({ tagName: 'option', text: node.label, attributes: { value: node.nodeId } }))
    )
    this.nodePicker.value = this.node.nodeId
  }
}
