import type { WorkspaceChangedFile, WorkspaceGitStatus } from '../../../shared/contract'
import { buildElement } from '../dom/buildElement'
import { changeMarkerOf, type ChangeMarker } from './changeMarker'

const NO_CHANGES_NOTE: string = 'No changes against HEAD.'
const TRUNCATED_NOTE: string = 'Showing the first 2,000 changes.'

export interface ChangesListOptions {
  /** A row was chosen: the owner shows that file's diff against HEAD. */
  readonly onOpenDiff: (input: { readonly path: string }) => void
}

/**
 * The Changes list (114.b.E, `code-editor.md` §2): every file of the worktree that differs from HEAD, in git's order,
 * with its change letter. Choosing a row asks the owner for the Monaco diff of that file (working tree vs `HEAD`).
 * It only draws the status it is given; reading the status is the workspace's job.
 */
export class ChangesList {
  readonly element: HTMLElement = buildElement({ tagName: 'nav', className: 'changes-list', attributes: { 'aria-label': 'Changes' } })
  private readonly options: ChangesListOptions
  /** The status drawn last, so a redraw of the same answer is skipped. */
  private drawnStatus: WorkspaceGitStatus | null = null

  constructor(options: ChangesListOptions) {
    this.options = options
    this.element.addEventListener('click', (event: MouseEvent): void => {
      const row: HTMLElement | null = event.target instanceof Element ? event.target.closest<HTMLElement>('.changes-list__row') : null
      if (row?.dataset.path !== undefined) this.options.onOpenDiff({ path: row.dataset.path })
    })
  }

  /** Draws the changes of a status; a repeat of the status drawn last changes nothing. */
  render({ gitStatus }: { readonly gitStatus: WorkspaceGitStatus }): void {
    if (gitStatus === this.drawnStatus) return
    this.drawnStatus = gitStatus
    const notes: string[] = [...(gitStatus.changes.length === 0 ? [NO_CHANGES_NOTE] : []), ...(gitStatus.truncated ? [TRUNCATED_NOTE] : [])]
    this.element.replaceChildren(
      ...gitStatus.changes.map((changedFile: WorkspaceChangedFile) => buildChangeRow({ changedFile })),
      ...notes.map((note: string) => buildElement({ tagName: 'div', className: 'changes-list__note', text: note }))
    )
  }
}

function buildChangeRow({ changedFile }: { readonly changedFile: WorkspaceChangedFile }): HTMLElement {
  const { path, change } = changedFile
  const marker: ChangeMarker = changeMarkerOf({ change })
  const slashIndex: number = path.lastIndexOf('/')
  return buildElement({
    tagName: 'button',
    className: 'changes-list__row',
    attributes: { type: 'button', title: `${path} — ${marker.label}`, 'data-path': path, 'data-change': change },
    children: [
      buildElement({ tagName: 'span', className: 'changes-list__name', text: path.slice(slashIndex + 1) }),
      buildElement({ tagName: 'span', className: 'changes-list__directory', text: slashIndex < 0 ? '' : path.slice(0, slashIndex) }),
      buildElement({ tagName: 'span', className: 'changes-list__marker', text: marker.letter, attributes: { 'aria-label': marker.label } })
    ]
  })
}
