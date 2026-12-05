/**
 * Per-snippet toggles (114 §3.4): line numbers, wrap and fold. The card's data attributes are the visible state;
 * CSS reads them, so a toggle never re-renders. The chat rebuilds its column from cached HTML on every change, so
 * choices are also kept here by snippet key and put back after each rebuild (`restore`).
 */

export interface SnippetViewState {
  readonly showLineNumbers: boolean
  readonly wrapLines: boolean
  /** Only meaningful for a foldable snippet (more than {@link FOLD_AFTER_LINES} lines). */
  readonly isExpanded: boolean
}

/** One user toggle on a card. */
export type SnippetToggle = 'lines' | 'wrap' | 'expand'

/** A snippet with more lines than this is folded to this many. */
export const FOLD_AFTER_LINES: number = 30
/** Line numbers are on by default for snippets with more lines than this. */
const LINE_NUMBERS_AFTER_LINES: number = 3
const DEFAULT_STORE_CAPACITY: number = 500
const SNIPPET_CARD_SELECTOR: string = '.codecard--snippet[data-snippet-key]'
const LINE_NUMBERS_ATTRIBUTE: string = 'data-line-numbers'
const WRAP_ATTRIBUTE: string = 'data-wrap'
const COLLAPSED_ATTRIBUTE: string = 'data-collapsed'
const LINES_BUTTON_SELECTOR: string = '[data-action="toggle-lines"]'
const WRAP_BUTTON_SELECTOR: string = '[data-action="toggle-wrap"]'

/**
 * The first-paint state of a snippet.
 *
 * @param {number} lineCount - Lines the snippet shows.
 * @returns {SnippetViewState} Line numbers on above three lines; no wrap; folded.
 */
export function defaultSnippetViewState({ lineCount }: { readonly lineCount: number }): SnippetViewState {
  return { showLineNumbers: lineCount > LINE_NUMBERS_AFTER_LINES, wrapLines: false, isExpanded: false }
}

/** The card attributes for a state. `data-collapsed` is present only on a foldable snippet. */
export function snippetViewAttributes({
  viewState,
  lineCount
}: {
  readonly viewState: SnippetViewState
  readonly lineCount: number
}): Record<string, string> {
  const attributes: Record<string, string> = {
    [LINE_NUMBERS_ATTRIBUTE]: onOff(viewState.showLineNumbers),
    [WRAP_ATTRIBUTE]: onOff(viewState.wrapLines)
  }
  if (lineCount > FOLD_AFTER_LINES) attributes[COLLAPSED_ATTRIBUTE] = onOff(!viewState.isExpanded)
  return attributes
}

const TOGGLED_STATE: Record<SnippetToggle, (state: SnippetViewState) => SnippetViewState> = {
  lines: (state: SnippetViewState): SnippetViewState => ({ ...state, showLineNumbers: !state.showLineNumbers }),
  wrap: (state: SnippetViewState): SnippetViewState => ({ ...state, wrapLines: !state.wrapLines }),
  expand: (state: SnippetViewState): SnippetViewState => ({ ...state, isExpanded: true })
}

/** Remembers the toggles users set, by snippet key, least recently used dropped first. */
export class SnippetViewStateStore {
  private readonly stateByKey: Map<string, SnippetViewState> = new Map<string, SnippetViewState>()
  private readonly capacity: number

  constructor({ capacity = DEFAULT_STORE_CAPACITY }: { readonly capacity?: number } = {}) {
    this.capacity = capacity
  }

  /**
   * Apply one toggle to a card and remember the card's new state.
   *
   * @param {HTMLElement} card - The `.codecard--snippet` that holds the clicked button.
   * @param {SnippetToggle} toggle - Which toggle the user clicked.
   */
  toggle({ card, toggle }: { readonly card: HTMLElement; readonly toggle: SnippetToggle }): void {
    const state: SnippetViewState = TOGGLED_STATE[toggle](readViewState({ card }))
    writeViewState({ card, state })
    const key: string | undefined = card.dataset.snippetKey
    if (key !== undefined) this.remember({ key, state })
  }

  /** Put the remembered state back on every snippet card under `root`. Cards nobody toggled keep their defaults. */
  restore({ root }: { readonly root: ParentNode }): void {
    for (const card of root.querySelectorAll<HTMLElement>(SNIPPET_CARD_SELECTOR)) {
      const state: SnippetViewState | undefined = this.stateByKey.get(card.dataset.snippetKey ?? '')
      if (state !== undefined) writeViewState({ card, state })
    }
  }

  private remember({ key, state }: { readonly key: string; readonly state: SnippetViewState }): void {
    this.stateByKey.delete(key)
    this.stateByKey.set(key, state)
    if (this.stateByKey.size <= this.capacity) return
    const oldestKey: string | undefined = this.stateByKey.keys().next().value
    if (oldestKey !== undefined) this.stateByKey.delete(oldestKey)
  }
}

/**
 * Give a rebuilt card the toggles of the card it replaces (its attributes and its buttons' pressed state).
 *
 * @param {HTMLElement} from - The card being replaced.
 * @param {HTMLElement} to - Its rebuilt copy; a fold applies only when it is foldable.
 */
export function copySnippetViewState({ from, to }: { readonly from: HTMLElement; readonly to: HTMLElement }): void {
  writeViewState({ card: to, state: readViewState({ card: from }) })
}

function readViewState({ card }: { readonly card: HTMLElement }): SnippetViewState {
  return {
    showLineNumbers: card.getAttribute(LINE_NUMBERS_ATTRIBUTE) === 'on',
    wrapLines: card.getAttribute(WRAP_ATTRIBUTE) === 'on',
    isExpanded: card.getAttribute(COLLAPSED_ATTRIBUTE) !== 'on'
  }
}

/** Writes the state on the card, and on its Lines and Wrap buttons as `aria-pressed` (114.b.D). */
function writeViewState({ card, state }: { readonly card: HTMLElement; readonly state: SnippetViewState }): void {
  card.setAttribute(LINE_NUMBERS_ATTRIBUTE, onOff(state.showLineNumbers))
  card.setAttribute(WRAP_ATTRIBUTE, onOff(state.wrapLines))
  if (card.hasAttribute(COLLAPSED_ATTRIBUTE)) card.setAttribute(COLLAPSED_ATTRIBUTE, onOff(!state.isExpanded))
  card.querySelector(LINES_BUTTON_SELECTOR)?.setAttribute('aria-pressed', String(state.showLineNumbers))
  card.querySelector(WRAP_BUTTON_SELECTOR)?.setAttribute('aria-pressed', String(state.wrapLines))
}

function onOff(isOn: boolean): 'on' | 'off' {
  return isOn ? 'on' : 'off'
}
