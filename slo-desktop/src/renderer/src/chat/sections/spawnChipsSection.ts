import { buildElement } from '../../dom/buildElement'
import { ROLE_TAG_TEXT } from '../../session/sessionTabStrip'
import type { SpawnChip } from '../../session/spawnLinks'
import type { TabStatus } from '../../session/sessionTabs'
import type { ToolChatRow } from '../chatTranscript'
import type { ToolRowSection } from '../toolRowSections'

/**
 * The spawn chips of a `launch_workflow` or `spawn_sub_agents` row (114 §5.7). Each chip is a button with
 * `data-action="open-session-tab"`, handled in `chat/actions/sessionActions.ts`; a child the list does not show
 * is a disabled chip. The chips come from the app, which knows the session list.
 *
 * The chips sit in the row's summary line (114.b.D, design §1), so they show while the row is folded. A chip reads
 * "role · label · status →", as "sub-agent · reviewer · running →".
 */

/** Where the section reads a row's chips. `DesktopApp` refreshes it before each chat render. */
export interface SpawnChipSource {
  chipsFor(input: { readonly row: ToolChatRow }): readonly SpawnChip[]
}

/** After the Open button (10) in the summary line. */
const SPAWN_CHIPS_ORDER: number = 50
const NOT_LISTED_SUFFIX: string = 'not listed'
const CHIP_PART_SEPARATOR: string = ' · '
const OPEN_TAB_ARROW: string = ' →'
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
    placement: 'header',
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
      text: [chip.label, NOT_LISTED_SUFFIX].join(CHIP_PART_SEPARATOR)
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
      buildElement({ tagName: 'span', text: `${chipCaptionOf({ chip })}${OPEN_TAB_ARROW}` })
    ]
  })
}

/** The role tag, label and status of a listed child; only the label for the aggregate chip, which has no role. */
function chipCaptionOf({ chip }: { readonly chip: SpawnChip }): string {
  if (chip.role === null) return chip.label
  const parts: readonly (string | undefined)[] = [ROLE_TAG_TEXT[chip.role], chip.label, chip.status]
  return parts.filter((part: string | undefined): part is string => part !== undefined).join(CHIP_PART_SEPARATOR)
}
