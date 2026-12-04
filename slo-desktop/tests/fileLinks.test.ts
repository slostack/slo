import { describe, expect, it } from 'vitest'
import { fileLinkOf, renderFileLinkHtml } from '../src/renderer/src/markdown/fileLinks'

/** 114.a.6 §6.7: which inline code spans in a reply become "open in editor" buttons. */
describe('fileLinkOf (114.a.6)', () => {
  it.each([
    ['src/a.ts', { path: 'src/a.ts', line: null }],
    ['src/a.ts:40', { path: 'src/a.ts', line: 40 }],
    ['README.md', { path: 'README.md', line: null }],
    ['a/b/c.py:7', { path: 'a/b/c.py', line: 7 }],
    ['@scope/pkg/index.tsx', { path: '@scope/pkg/index.tsx', line: null }],
    ['Cargo.lock', { path: 'Cargo.lock', line: null }],
    ['src/a.ts:0', { path: 'src/a.ts', line: null }]
  ])('matches %s', (text: string, expected: unknown) => {
    expect(fileLinkOf({ text })).toEqual(expected)
  })

  it.each(['e.g.', 'v1.2', 'foo.bar.baz()', 'my file.ts', 'https://example.com/a.ts', 'a.b', 'src/a.ts:123456789012', 'src/', '../a.ts', '/etc/hosts'])(
    'rejects %s',
    (text: string) => {
      expect(fileLinkOf({ text })).toBeNull()
    }
  )
})

describe('renderFileLinkHtml (114.a.6)', () => {
  it('is a button naming the open-in-editor action, with escaped attributes and no inline handler', () => {
    const html: string = renderFileLinkHtml({ text: 'a&b.ts:3', link: { path: 'a&b.ts', line: 3 } })

    expect(html).toBe(
      '<button class="file-link" type="button" data-action="open-in-editor" data-path="a&amp;b.ts" data-line="3" data-mode="file"><code>a&amp;b.ts:3</code></button>'
    )
    expect(html).not.toMatch(/\son\w+=/)
  })

  it('leaves data-line out when the span names no line', () => {
    expect(renderFileLinkHtml({ text: 'src/a.ts', link: { path: 'src/a.ts', line: null } })).not.toContain('data-line')
  })
})
