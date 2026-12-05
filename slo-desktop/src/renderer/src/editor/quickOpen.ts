import type { WorkspaceFileIndex } from '../../../shared/contract'
import { buildElement } from '../dom/buildElement'
import { fuzzyMatchPaths, type FuzzyPathMatch } from './fuzzyMatch'

/** Rows the list shows at once; more would only slow typing. */
const RESULT_LIMIT: number = 50
const TRUNCATED_NOTE: string = 'Only part of this worktree is indexed.'

export interface QuickOpenOptions {
  /** The worktree index; the owner caches it (30 s). */
  readonly listFiles: () => Promise<WorkspaceFileIndex>
  readonly onOpenFile: (input: { readonly path: string }) => void
}

/**
 * ⌘P quick open (114 §6.5.4): an input over the panel and a ranked list of files. ↑ and ↓ move the choice,
 * Enter opens it, Escape closes.
 */
export class QuickOpen {
  readonly element: HTMLElement
  private readonly options: QuickOpenOptions
  private readonly inputElement: HTMLInputElement = buildElement({
    tagName: 'input',
    className: 'quick-open__input',
    attributes: { type: 'text', placeholder: 'Go to file', 'aria-label': 'Go to file', spellcheck: 'false' }
  })
  private readonly listElement: HTMLElement = buildElement({ tagName: 'div', className: 'quick-open__list', attributes: { role: 'listbox' } })
  private readonly noteElement: HTMLElement = buildElement({ tagName: 'div', className: 'quick-open__note', text: TRUNCATED_NOTE })
  private index: WorkspaceFileIndex = { paths: [], truncated: false }
  private matches: FuzzyPathMatch[] = []
  private selectedIndex: number = 0

  constructor(options: QuickOpenOptions) {
    this.options = options
    this.element = buildElement({
      tagName: 'div',
      className: 'quick-open',
      // No dialog role: it is a popup of the panel, and the window's one dialog is the provider dialog.
      attributes: { 'aria-label': 'Go to file' },
      children: [this.inputElement, this.listElement, this.noteElement]
    })
    this.element.hidden = true
    this.inputElement.addEventListener('input', (): void => this.filter())
    this.inputElement.addEventListener('keydown', (event: KeyboardEvent): void => this.handleKey({ event }))
    this.listElement.addEventListener('click', (event: MouseEvent): void => {
      const row: HTMLElement | null = event.target instanceof Element ? event.target.closest<HTMLElement>('[data-path]') : null
      if (row !== null) this.choose({ path: row.dataset.path ?? '' })
    })
  }

  /** Shows the dialog with an empty query, loads the index and focuses the input. */
  async open(): Promise<void> {
    this.inputElement.value = ''
    this.element.hidden = false
    this.inputElement.focus()
    this.index = await this.options.listFiles()
    this.noteElement.hidden = !this.index.truncated
    this.filter()
  }

  close(): void {
    this.element.hidden = true
  }

  private filter(): void {
    this.matches = fuzzyMatchPaths({ query: this.inputElement.value, paths: this.index.paths, limit: RESULT_LIMIT })
    this.selectedIndex = 0
    this.draw()
  }

  private handleKey({ event }: { readonly event: KeyboardEvent }): void {
    switch (event.key) {
      case 'ArrowDown':
      case 'ArrowUp':
        event.preventDefault()
        this.moveSelection({ step: event.key === 'ArrowDown' ? 1 : -1 })
        return
      case 'Enter': {
        event.preventDefault()
        const chosen: FuzzyPathMatch | undefined = this.matches[this.selectedIndex]
        if (chosen !== undefined) this.choose({ path: chosen.path })
        return
      }
      case 'Escape':
        event.preventDefault()
        event.stopPropagation()
        this.close()
        return
    }
  }

  private moveSelection({ step }: { readonly step: number }): void {
    if (this.matches.length === 0) return
    this.selectedIndex = (this.selectedIndex + step + this.matches.length) % this.matches.length
    this.draw()
  }

  private choose({ path }: { readonly path: string }): void {
    this.close()
    this.options.onOpenFile({ path })
  }

  private draw(): void {
    this.listElement.replaceChildren(
      ...this.matches.map((match: FuzzyPathMatch, index: number) =>
        buildElement({
          tagName: 'div',
          className: index === this.selectedIndex ? 'quick-open__row quick-open__row--selected' : 'quick-open__row',
          attributes: { role: 'option', 'aria-selected': String(index === this.selectedIndex), 'data-path': match.path },
          children: [
            buildElement({ tagName: 'span', className: 'quick-open__name', text: match.name }),
            buildElement({ tagName: 'span', className: 'quick-open__directory', text: match.directory })
          ]
        })
      )
    )
  }
}
