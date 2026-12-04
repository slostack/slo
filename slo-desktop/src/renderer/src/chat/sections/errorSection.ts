import { buildElement } from '../../dom/buildElement'
import type { ToolChatRow } from '../chatTranscript'
import type { ToolRowSection } from '../toolRowSections'

/** A tool's error message, as plain text. */
export const errorSection: ToolRowSection = {
  name: 'error',
  order: 200,
  build: ({ row }: { readonly row: ToolChatRow }): readonly Node[] =>
    row.errorMessage === null ? [] : [buildElement({ tagName: 'p', className: 'tool__error', text: row.errorMessage })]
}
