import type { SnippetToggle, SnippetViewStateStore } from '../../markdown/snippet/snippetViewState'
import type { ChatActionContext, ChatActionRegistry } from '../chatActionRegistry'
import { copyCardText, type CopyText } from './cardCopy'

/** Snippet card actions (114 §3.4): Copy, Lines, Wrap and Show all. */

export interface RegisterSnippetActionsOptions {
  readonly registry: ChatActionRegistry
  readonly copyText: CopyText
  /** Remembers the toggles so they survive the next column rebuild. */
  readonly viewStates: SnippetViewStateStore
}

const TOGGLE_BY_ACTION: Readonly<Record<string, SnippetToggle>> = {
  'toggle-lines': 'lines',
  'toggle-wrap': 'wrap',
  'expand-snippet': 'expand'
}

/** Register the snippet card actions on the chat's registry. */
export function registerSnippetActions({ registry, copyText, viewStates }: RegisterSnippetActionsOptions): void {
  registry.register({
    action: 'copy',
    // The code's text is the raw source: line numbers are CSS, and every line holds its own line break.
    handler: ({ trigger }: ChatActionContext): Promise<void> =>
      copyCardText({ button: trigger, text: trigger.closest('.codecard')?.querySelector('code')?.textContent ?? null, copyText })
  })
  for (const [action, toggle] of Object.entries(TOGGLE_BY_ACTION)) {
    registry.register({ action, handler: ({ trigger }: ChatActionContext): void => toggleSnippet({ trigger, toggle, viewStates }) })
  }
}

function toggleSnippet({
  trigger,
  toggle,
  viewStates
}: {
  readonly trigger: HTMLElement
  readonly toggle: SnippetToggle
  readonly viewStates: SnippetViewStateStore
}): void {
  const card: HTMLElement | null = trigger.closest<HTMLElement>('.codecard--snippet')
  if (card !== null) viewStates.toggle({ card, toggle })
}
