import type { NodeId, SettingsBridge, SloInstructionDocument, SloInstructionList, SloInstructionPath } from '../../../shared/contract'
import { bridgeErrorCodeOf } from '../app/bridgeErrors'
import { buildElement } from '../dom/buildElement'
import type { OpenInEditorOutcome } from '../editor/editorIntent'
import { renderMarkdown } from '../markdown/renderMarkdown'
import { NodeFileEditor } from './nodeFileEditor'
import { describeSettingsFailure, type ReportStatus, type SettingsNode, type SettingsSection } from './settingsSection'
import { SloInstructionSource } from './sloInstructionSource'

/** How the chosen file is shown: the Markdown reader, or the 114 editor. */
type InstructionMode = 'read' | 'edit'

/** One tab: the file it edits and how the page names it. */
interface InstructionTab {
  readonly path: SloInstructionPath
  readonly label: string
}

const INSTRUCTION_TABS: readonly InstructionTab[] = [
  { path: 'SLO.md', label: 'SLO.md' },
  { path: 'ALWAYS_FOLLOW.md', label: 'Always follow' }
]

export interface SloInstructionsSectionOptions {
  readonly bridge: SettingsBridge
  readonly report: ReportStatus
  /** Whether the Settings page shows this section now (the editor checks the disk only then). */
  readonly isVisible: () => boolean
}

/**
 * The SLO.md section of the Settings page (114.b.S2): one tab per instruction file of the node's `~/.slo` — its own
 * SLO.md, which Slo reads first in every session, and ALWAYS_FOLLOW.md, which Slo reads last — each shown in a Markdown
 * reader or the 114 editor. A missing file is created empty when the user chooses Edit; Slo skips a blank file.
 *
 * Tell, don't ask: the section tells the bridge to list, read and create, and tells the {@link NodeFileEditor} to open
 * a file; saving, conflicts and reloads are the editor's.
 */
export class SloInstructionsSection implements SettingsSection {
  readonly element: HTMLElement
  private readonly options: SloInstructionsSectionOptions
  private readonly editor: NodeFileEditor
  private readonly tabList: HTMLElement = buildTabList()
  private readonly modeBar: HTMLElement = buildModeBar()
  private readonly captionElement: HTMLElement = buildElement({ tagName: 'p', className: 'settings-intro instructions-caption' })
  private readonly readerSlot: HTMLElement = buildElement({ tagName: 'div', className: 'instructions-detail__reader' })
  private node: SettingsNode | null = null
  private list: SloInstructionList | null = null
  private path: SloInstructionPath = 'SLO.md'
  private mode: InstructionMode = 'read'
  /** Numbers each reader draw, so a slow read never replaces a newer one. */
  private latestReaderDraw: number = 0

  constructor(options: SloInstructionsSectionOptions) {
    this.options = options
    this.editor = new NodeFileEditor({
      sourceOf: ({ nodeId }: { readonly nodeId: NodeId }): SloInstructionSource => new SloInstructionSource({ bridge: options.bridge, nodeId }),
      isVisible: options.isVisible,
      showNotice: options.report
    })
    this.element = buildElement({
      tagName: 'section',
      className: 'instructions-section',
      attributes: { 'aria-label': 'SLO.md' },
      children: [
        buildElement({
          tagName: 'div',
          className: 'instructions-head',
          children: [buildElement({ tagName: 'h2', className: 'settings-heading', text: 'SLO.md' }), this.tabList, this.modeBar]
        }),
        this.captionElement,
        buildElement({ tagName: 'div', className: 'instructions-detail', children: [this.readerSlot, this.editor.element] })
      ]
    })
    this.element.addEventListener('click', (event: MouseEvent): void => this.handleClick({ event }))
    this.renderTabs()
  }

  async showNode({ node }: { readonly node: SettingsNode }): Promise<void> {
    if (this.node?.nodeId !== node.nodeId) this.editor.hide()
    this.node = node
    this.mode = 'read'
    if (await this.loadList()) await this.showMode({ mode: 'read' })
  }

  dispose(): void {
    this.editor.dispose()
  }

  private handleClick({ event }: { readonly event: MouseEvent }): void {
    const target: Element | null = event.target instanceof Element ? event.target : null
    const tabButton: HTMLElement | null = target?.closest<HTMLElement>('[data-instruction-path]') ?? null
    const modeButton: HTMLElement | null = target?.closest<HTMLElement>('[data-instruction-mode]') ?? null
    if (tabButton !== null) void this.selectTab({ path: tabButton.dataset.instructionPath as SloInstructionPath })
    else if (modeButton !== null) void this.showMode({ mode: modeButton.dataset.instructionMode === 'edit' ? 'edit' : 'read' })
  }

  private async selectTab({ path }: { readonly path: SloInstructionPath }): Promise<void> {
    this.path = path
    await this.showMode({ mode: 'read' })
  }

  /** Reads which files the node has; a failure keeps the old list and reports. Resolves whether the list loaded. */
  private async loadList(): Promise<boolean> {
    const node: SettingsNode | null = this.node
    if (node === null) return false
    try {
      this.list = await this.options.bridge.listSloInstructions({ nodeId: node.nodeId })
    } catch (error: unknown) {
      this.options.report({ message: describeSettingsFailure({ error, node }) })
      return false
    }
    return true
  }

  /** Shows the chosen file in the reader (the editor's buffer when it is open there) or in the editor. */
  private async showMode({ mode }: { readonly mode: InstructionMode }): Promise<void> {
    this.mode = mode
    this.renderTabs()
    const node: SettingsNode | null = this.node
    const sloInstructionDocument: SloInstructionDocument | undefined = this.chosenDocument()
    if (node === null || this.list === null || sloInstructionDocument === undefined) return
    if (mode === 'edit') await this.openInEditor({ node, folder: this.list.folder, sloInstructionDocument })
    else await this.drawReader({ node, sloInstructionDocument })
  }

  /** Opens the file in the editor, creating it empty first when the node has none (the editor opens existing files). */
  private async openInEditor({ node, folder, sloInstructionDocument }: { readonly node: SettingsNode; readonly folder: string; readonly sloInstructionDocument: SloInstructionDocument }): Promise<void> {
    if (!sloInstructionDocument.exists && !(await this.createEmptyFile({ node, path: sloInstructionDocument.path }))) return
    const outcome: OpenInEditorOutcome = await this.editor.open({ node, folder, path: sloInstructionDocument.path })
    if (outcome.kind !== 'opened') this.options.report({ message: outcome.message })
  }

  /** Creates the file empty; a file that appeared meanwhile is kept. Resolves whether the file now exists. */
  private async createEmptyFile({ node, path }: { readonly node: SettingsNode; readonly path: SloInstructionPath }): Promise<boolean> {
    try {
      await this.options.bridge.writeSloInstructionFile({ nodeId: node.nodeId, path, text: '', precondition: 'must_not_exist' })
    } catch (error: unknown) {
      if (bridgeErrorCodeOf(error) !== 'file_changed') {
        this.options.report({ message: describeSettingsFailure({ error, node }) })
        return false
      }
    }
    return this.loadList()
  }

  /** Draws the reader: the editor's buffer when the file is open there, else the node's file, else the missing note. */
  private async drawReader({ node, sloInstructionDocument }: { readonly node: SettingsNode; readonly sloInstructionDocument: SloInstructionDocument }): Promise<void> {
    const draw: number = ++this.latestReaderDraw
    let text: string | null = this.editor.bufferText({ nodeId: node.nodeId, path: sloInstructionDocument.path })
    if (text === null && sloInstructionDocument.exists) {
      try {
        text = (await this.options.bridge.readSloInstructionFile({ nodeId: node.nodeId, path: sloInstructionDocument.path })).text
      } catch (error: unknown) {
        this.options.report({ message: describeSettingsFailure({ error, node }) })
        return
      }
    }
    if (draw === this.latestReaderDraw && this.mode === 'read') this.readerSlot.replaceChildren(renderInstructionDocument({ path: sloInstructionDocument.path, text }))
  }

  private chosenDocument(): SloInstructionDocument | undefined {
    return this.list?.documents.find((sloInstructionDocument: SloInstructionDocument) => sloInstructionDocument.path === this.path)
  }

  private renderTabs(): void {
    for (const tab of this.tabList.querySelectorAll<HTMLElement>('[data-instruction-path]')) {
      tab.setAttribute('aria-selected', String(tab.dataset.instructionPath === this.path))
    }
    for (const button of this.modeBar.querySelectorAll<HTMLElement>('[data-instruction-mode]')) {
      button.setAttribute('aria-pressed', String(button.dataset.instructionMode === this.mode))
    }
    this.captionElement.textContent = this.list === null ? '' : captionOf({ folder: this.list.folder, path: this.path })
    this.readerSlot.hidden = this.mode !== 'read'
    if (this.mode === 'read') this.editor.hide()
  }
}

/** How Slo reads the file, in the words the tab shows under its title. */
function captionOf({ folder, path }: { readonly folder: string; readonly path: SloInstructionPath }): string {
  const file: string = `${folder}/${path}`
  if (path === 'SLO.md') {
    return `Slo reads ${file} first in every session on this node, before the project's own SLO.md. While it has text, the AGENTS.md and CLAUDE.md next to it are not read. Sessions started from now on use it.`
  }
  return `Slo reads ${file} last in every session on this node, after the project's files, so these prompts have the final word. Sessions started from now on use it.`
}

/** The reader: the file's Markdown through the chat's sanitized renderer, or a note when the node has no such file. */
function renderInstructionDocument({ path, text }: { readonly path: SloInstructionPath; readonly text: string | null }): HTMLElement {
  if (text === null) return buildElement({ tagName: 'p', className: 'instruction-reader', text: `No ${path} yet. Choose Edit to write one.` })
  const body: HTMLElement = buildElement({ tagName: 'div', className: 'md' })
  // renderMarkdown sanitizes its output (DOMPurify), as the chat relies on for every answer.
  body.innerHTML = renderMarkdown({ source: text })
  return buildElement({ tagName: 'article', className: 'instruction-reader', children: [body] })
}

function buildTabList(): HTMLElement {
  return buildElement({
    tagName: 'div',
    className: 'instructions-tabs',
    attributes: { role: 'tablist', 'aria-label': 'Instruction files' },
    children: INSTRUCTION_TABS.map((tab: InstructionTab) =>
      buildElement({ tagName: 'button', className: 'instructions-tab', text: tab.label, attributes: { type: 'button', role: 'tab', 'data-instruction-path': tab.path } })
    )
  })
}

function buildModeBar(): HTMLElement {
  return buildElement({
    tagName: 'div',
    className: 'instructions-modes',
    attributes: { role: 'group', 'aria-label': 'Show the file as' },
    children: [
      buildElement({ tagName: 'button', className: 'btn', text: 'Read', attributes: { type: 'button', 'data-instruction-mode': 'read' } }),
      buildElement({ tagName: 'button', className: 'btn', text: 'Edit', attributes: { type: 'button', 'data-instruction-mode': 'edit' } })
    ]
  })
}
