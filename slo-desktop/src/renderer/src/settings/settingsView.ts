import '../styles/settings.css'
import { LOCAL_NODE_ID, type NodeView, type SettingsBridge, type SloDesktopBridge } from '../../../shared/contract'
import { buildElement } from '../dom/buildElement'
import { UserSkillsSection } from '../skills/userSkillsSection'
import { EnvironmentSection } from './environmentSection'
import { ProvidersSection } from './providersSection'
import { RemoteSection, type RemoteNodeActions, type RemoteNodesState } from './remoteSection'
import { SessionsSection } from './sessionsSection'
import type { ReportStatus, SettingsNode, SettingsSection } from './settingsSection'
import { SloInstructionsSection } from './sloInstructionsSection'

/** The sections of the Settings page, in nav order. */
const SETTINGS_SECTION_NAMES = ['providers', 'remote', 'sessions', 'environment', 'slo_instructions', 'user_skills'] as const

/** One section of the Settings page. */
export type SettingsSectionName = (typeof SETTINGS_SECTION_NAMES)[number]

/** How a section shows in the nav, and whether the node picker applies to it. */
interface SettingsSectionSpec {
  readonly label: string
  /** True when the section shows the chosen node's data; the picker is hidden for the others. */
  readonly isNodeScoped: boolean
}

const SECTION_SPECS: Readonly<Record<SettingsSectionName, SettingsSectionSpec>> = {
  providers: { label: 'Providers', isNodeScoped: false },
  remote: { label: 'Remote nodes', isNodeScoped: false },
  sessions: { label: 'Sessions', isNodeScoped: false },
  environment: { label: 'Environment', isNodeScoped: true },
  // 114.b.S2
  slo_instructions: { label: 'SLO.md', isNodeScoped: true },
  user_skills: { label: 'User skills', isNodeScoped: true }
}
const LOCAL_NODE: SettingsNode = { nodeId: LOCAL_NODE_ID, label: 'Local' }

/** The bridge methods the page and its sections call: the settings tab's, the node list for the picker, the hidden list. */
export type SettingsViewBridge = SettingsBridge & Pick<SloDesktopBridge, 'listNodes' | 'listHiddenSessions'>

/**
 * What the page asks of `DesktopApp`, the one owner of providers, remote nodes and hidden sessions. The page reports
 * the user's choice; the owner does it and keeps the rest of the app consistent with it.
 */
export interface SettingsActions extends RemoteNodeActions {
  /** Opens the provider dialog (113.a.2.8 A1). */
  readonly openProviders: () => Promise<void>
  /** Restores a hidden local session (113.a.2.3 §6.4). Reports its own failure; never rejects. */
  readonly restoreHiddenSession: (input: { readonly sessionId: string }) => Promise<void>
}

/** What `DesktopApp` gives the page: the bridge calls it makes itself, and the owner of every other choice. */
export interface SettingsViewOptions {
  readonly bridge: SettingsViewBridge
  readonly actions: SettingsActions
}

/**
 * The Settings page (114.b.S): a full-window page over the app with a node picker, a section nav and one status line
 * the sections report to. Providers, Remote nodes and Sessions (the hidden list with Restore) moved here from the
 * sidebar, which keeps Settings as its only navigation. Environment, SLO.md (114.b.S2) and User skills belong to a
 * node: the picker lists the local node and every connected remote node, and each request goes to that node's one
 * helper. The other sections are not node-scoped, so the picker hides while they show.
 *
 * WHO: `DesktopApp` mounts it once, pushes the node roster through {@link showRemoteNodes}, and the sidebar's
 * Settings button {@link open}s it on Environment.
 */
export class SettingsView {
  readonly element: HTMLElement
  private readonly sections: Readonly<Record<SettingsSectionName, SettingsSection>>
  private readonly userSkills: UserSkillsSection
  private readonly sloInstructions: SloInstructionsSection
  private readonly remote: RemoteSection
  private readonly bridge: SettingsViewBridge
  private readonly nodePicker: HTMLSelectElement = buildElement({
    tagName: 'select',
    className: 'settings-view__node',
    attributes: { 'data-control': 'settings-node', 'aria-label': 'Node' }
  })
  private readonly nodePickerLabel: HTMLElement = buildElement({ tagName: 'label', className: 'settings-view__node-label', children: ['Node', this.nodePicker] })
  private readonly navElement: HTMLElement
  private readonly statusElement: HTMLElement = buildElement({ tagName: 'p', className: 'settings-status', attributes: { role: 'status' } })
  private nodes: readonly SettingsNode[] = [LOCAL_NODE]
  private node: SettingsNode = LOCAL_NODE
  private shownSection: SettingsSectionName = 'environment'
  /** Counts {@link showSection} calls, so {@link open} can tell that the user chose a section while it read the nodes. */
  private sectionShowCount: number = 0

  constructor({ bridge, actions }: SettingsViewOptions) {
    this.bridge = bridge
    const report: ReportStatus = ({ message }: { readonly message: string }): void => {
      this.statusElement.textContent = message
    }
    this.userSkills = new UserSkillsSection({ bridge, report, isVisible: (): boolean => !this.element.hidden && this.shownSection === 'user_skills' })
    this.sloInstructions = new SloInstructionsSection({
      bridge,
      report,
      isVisible: (): boolean => !this.element.hidden && this.shownSection === 'slo_instructions'
    })
    this.remote = new RemoteSection({ actions })
    this.sections = {
      providers: new ProvidersSection({ openProviders: actions.openProviders }),
      remote: this.remote,
      sessions: new SessionsSection({ bridge, restoreHiddenSession: actions.restoreHiddenSession, report }),
      environment: new EnvironmentSection({ bridge, report }),
      slo_instructions: this.sloInstructions,
      user_skills: this.userSkills
    }
    this.navElement = buildElement({
      tagName: 'nav',
      className: 'settings-view__nav',
      attributes: { 'aria-label': 'Settings sections' },
      children: SETTINGS_SECTION_NAMES.map((section: SettingsSectionName) =>
        buildElement({ tagName: 'button', className: 'settings-nav-item', text: SECTION_SPECS[section].label, attributes: { type: 'button', 'data-settings-section': section } })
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
            this.nodePickerLabel,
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
              children: [this.statusElement, ...SETTINGS_SECTION_NAMES.map((section: SettingsSectionName): HTMLElement => this.sections[section].element)]
            })
          ]
        })
      ]
    })
    this.element.hidden = true
    this.element.addEventListener('click', (event: MouseEvent): void => this.handleClick({ event }))
    this.nodePicker.addEventListener('change', (): void => void this.chooseNode({ nodeId: this.nodePicker.value }))
  }

  /**
   * Shows the page on a section, with a fresh node list, and loads that section for the chosen node. A section chosen
   * in the nav while the node list is read wins: it already loaded, so this one is not shown over it.
   */
  async open({ section }: { readonly section: SettingsSectionName }): Promise<void> {
    this.element.hidden = false
    const sectionShowsBeforeRead: number = this.sectionShowCount
    await this.refreshNodes()
    if (this.sectionShowCount !== sectionShowsBeforeRead) return
    await this.showSection({ section })
  }

  /** Hides the page. A provider dialog opened from it stays open: its owner is `DesktopApp`. */
  close(): void {
    this.element.hidden = true
  }

  /** Disposes the sections' file editors. The page lives as long as the window; `DesktopApp.dispose` calls it. */
  dispose(): void {
    this.userSkills.dispose()
    this.sloInstructions.dispose()
  }

  /** Redraws Remote nodes from the app's roster. `DesktopApp` calls it on every roster or session list change. */
  showRemoteNodes(state: RemoteNodesState): void {
    this.remote.showRemoteNodes(state)
  }

  private handleClick({ event }: { readonly event: MouseEvent }): void {
    const target: Element | null = event.target instanceof Element ? event.target : null
    if (target?.closest('[data-settings-action="close"]') != null) {
      this.close()
      return
    }
    const section: string | undefined = target?.closest<HTMLElement>('[data-settings-section]')?.dataset.settingsSection
    if (isSettingsSectionName(section)) void this.showSection({ section })
  }

  private async showSection({ section }: { readonly section: SettingsSectionName }): Promise<void> {
    this.sectionShowCount += 1
    this.shownSection = section
    this.statusElement.textContent = ''
    this.nodePickerLabel.hidden = !SECTION_SPECS[section].isNodeScoped
    for (const name of SETTINGS_SECTION_NAMES) this.sections[name].element.hidden = name !== section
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

/** True when a nav button's `data-settings-section` names a section of the page. One argument: a type predicate cannot name a destructured option. */
function isSettingsSectionName(section: string | undefined): section is SettingsSectionName {
  return SETTINGS_SECTION_NAMES.some((name: SettingsSectionName): boolean => name === section)
}
