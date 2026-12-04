import type { WorkingTreeChange } from '../../../shared/contract'

/** How the explorer and the Changes list show one kind of change (114.b.E). */
export interface ChangeMarker {
  /** One letter, as VS Code and `git status --short` show it. */
  readonly letter: string
  /** The kind in words, for tooltips and screen readers. */
  readonly label: string
}

/** The one table of change letters, shared by the explorer and the Changes list. */
const CHANGE_MARKER_BY_KIND: Readonly<Record<WorkingTreeChange, ChangeMarker>> = {
  modified: { letter: 'M', label: 'Modified' },
  added: { letter: 'A', label: 'Added' },
  deleted: { letter: 'D', label: 'Deleted' },
  untracked: { letter: 'U', label: 'Untracked' }
}

/** The letter and words of one kind of change. */
export function changeMarkerOf({ change }: { readonly change: WorkingTreeChange }): ChangeMarker {
  return CHANGE_MARKER_BY_KIND[change]
}
