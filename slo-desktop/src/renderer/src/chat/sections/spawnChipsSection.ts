import { buildElement } from '../../dom/buildElement'
import type { SpawnChip } from '../../session/spawnLinks'
import type { TabStatus } from '../../session/sessionTabs'
import type { ToolChatRow } from '../chatTranscript'
import type { ToolRowSection } from '../toolRowSections'

/**
 * The spawn chips of a `launch_workflow` or `spawn_sub_agents` row (114 §5.7). Each chip is a button with
 * `data-action="open-session-tab"`, handled in `chat/actions/sessionActions.ts`; a child the list does not show
 * is a disabled chip. The chips come from the app, which knows the session list.
 */

/** Where the section reads a row's chips. `DesktopApp` refreshes it before each chat render. */
export interface SpawnChipSource {
  chipsFor(input: { readonly row: ToolChatRow }): readonly SpawnChip[]
}

/** Before the output (100), so the links show first when the row is opened. */
const SPAWN_CHIPS_ORDER: number = 50
const NOT_LISTED_SUFFIX: string = 'not listed'
const STATUS_GLYPH_CLASS: Record<TabStatus, string> = {
  running: 'st--working',
  idle: 'st--idle',
  done: 'st--done',
  failed: 'st--failed',
  stopped: 'st--idle'
}

/**
 * Build the spawn chip section.
 *
 * @param {object} input - Where the chips come from.
 * @param {SpawnChipSource} input.source - The chips of each row.
 * @returns {ToolRowSection} The section to register on the chat's `ToolRowSections`.
 */
export function createSpawnChipsSection({ source }: { readonly source: SpawnChipSource }): ToolRowSection {
  return {
    name: 'spawn-chips',
    order: SPAWN_CHIPS_ORDER,
    build: ({ row }: { readonly row: ToolChatRow }): readonly Node[] => {
      const chips: readonly SpawnChip[] = source.chipsFor({ row })
      if (chips.length === 0) return []
      return [buildElement({ tagName: 'div', className: 'spawn-chips', children: chips.map((chip: SpawnChip): HTMLElement => buildChip({ chip })) })]
    }
  }
}

function buildChip({ chip }: { readonly chip: SpawnChip }): HTMLElement {
  if (chip.status === 'not_listed') {
    return buildElement({
      tagName: 'button',
      className: 'spawn-chip',
      attributes: { type: 'button', disabled: '', 'data-status': chip.status },
      text: `${chip.label} · ${NOT_LISTED_SUFFIX}`
    })
  }
  return buildElement({
    tagName: 'button',
    className: 'spawn-chip',
    attributes: {
      type: 'button',
      'data-action': 'open-session-tab',
      'data-session-id': chip.childSessionId,
      'data-status': chip.status,
      title: 'Open this sub-agent tab'
    },
    children: [
      buildElement({ tagName: 'span', className: `st ${STATUS_GLYPH_CLASS[chip.status]}`, attributes: { 'aria-hidden': 'true' } }),
      buildElement({ tagName: 'span', text: chip.label })
    ]
  })
}
