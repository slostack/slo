// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { ToolChatRow } from '../src/renderer/src/chat/chatTranscript'
import { ToolRowSections, createChatToolRowSections, type ToolRowSection } from '../src/renderer/src/chat/toolRowSections'

/** 114 §3.5 "The tool-row seam": the row body is an ordered list of sections. */

function toolRow({ output = null, errorMessage = null }: { readonly output?: string | null; readonly errorMessage?: string | null }): ToolChatRow {
  return {
    kind: 'tool',
    key: 'tool:1',
    toolCallId: 'call-1',
    toolName: 'bash',
    inputPreview: 'ls',
    state: errorMessage === null ? 'done' : 'failed',
    output,
    errorMessage,
    fileChange: null
  }
}

function textSection({ name, order }: { readonly name: string; readonly order: number }): ToolRowSection {
  return { name, order, build: (): Node[] => [document.createTextNode(name)] }
}

afterEach(() => {
  vi.restoreAllMocks()
})

describe('ToolRowSections (114 §3.5)', () => {
  it('builds sections in ascending order whatever the registration order', () => {
    const sections: ToolRowSections = new ToolRowSections()
    sections.register({ section: textSection({ name: 'late', order: 300 }) })
    sections.register({ section: textSection({ name: 'early', order: 100 }) })

    const nodes: readonly Node[] = sections.buildBody({ row: toolRow({}) })

    expect(nodes.map((node: Node): string | null => node.textContent)).toEqual(['early', 'late'])
  })

  it('keeps the other sections when one section throws', () => {
    const error = vi.spyOn(console, 'error').mockImplementation((): void => undefined)
    const sections: ToolRowSections = new ToolRowSections()
    sections.register({ section: textSection({ name: 'first', order: 100 }) })
    sections.register({
      section: {
        name: 'broken',
        order: 200,
        build: (): Node[] => {
          throw new Error('bad input')
        }
      }
    })
    sections.register({ section: textSection({ name: 'last', order: 300 }) })

    const nodes: readonly Node[] = sections.buildBody({ row: toolRow({}) })

    expect(nodes.map((node: Node): string | null => node.textContent)).toEqual(['first', 'last'])
    expect(error).toHaveBeenCalledWith('[slo-desktop] tool row section failed', { section: 'broken' })
  })

  it('throws when two sections share a name', () => {
    const sections: ToolRowSections = new ToolRowSections()
    sections.register({ section: textSection({ name: 'output', order: 100 }) })

    expect(() => sections.register({ section: textSection({ name: 'output', order: 200 }) })).toThrow('output')
  })

  it('shows the output as before: a pre with the plain output, then the error paragraph', () => {
    const nodes: readonly Node[] = createChatToolRowSections().buildBody({ row: toolRow({ output: '<b>a</b>\nb', errorMessage: 'exit 1' }) })

    expect(nodes.map((node: Node): string => (node as Element).outerHTML)).toEqual([
      '<pre class="tool__out">&lt;b&gt;a&lt;/b&gt;\nb</pre>',
      '<p class="tool__error">exit 1</p>'
    ])
  })

  it('shows nothing when the row has neither output nor error', () => {
    expect(createChatToolRowSections().buildBody({ row: toolRow({}) })).toEqual([])
  })
})
