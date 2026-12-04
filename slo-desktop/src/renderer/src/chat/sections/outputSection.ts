import { buildElement } from '../../dom/buildElement'
import type { ToolChatRow } from '../chatTranscript'
import type { ToolRowSection } from '../toolRowSections'

/** A tool's output as plain text in a `<pre>`: never parsed as Markdown (113.a.2.1 §7.2). */
export const outputSection: ToolRowSection = {
  name: 'output',
  order: 100,
  build: ({ row }: { readonly row: ToolChatRow }): readonly Node[] =>
    row.output === null ? [] : [buildElement({ tagName: 'pre', className: 'tool__out', text: row.output })]
}
