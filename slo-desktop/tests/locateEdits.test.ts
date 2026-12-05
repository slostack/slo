import { describe, expect, it } from 'vitest'
import { locateEditsInFile } from '../src/renderer/src/markdown/diff/locateEdits'

/**
 * 114.a.6 §6.7: an `edit` row gets its whole-file context only when every replacement is found exactly once in the
 * file as it is now; the old text is rebuilt by reversing the edits.
 */
describe('locateEditsInFile (114.a.6)', () => {
  const before: string = 'one\ntwo\nthree\nfour\nfive\n'

  it('locates an edit whose new text appears once and rebuilds the old file', () => {
    const currentText: string = 'one\nTWO\nthree\nfour\nfive\n'

    expect(locateEditsInFile({ currentText, edits: [{ oldText: 'two', newText: 'TWO' }] })).toEqual({ oldText: before, newText: currentText })
  })

  it('does not locate a new text that appears twice', () => {
    expect(locateEditsInFile({ currentText: 'x\nx\n', edits: [{ oldText: 'y', newText: 'x' }] })).toBeNull()
  })

  it('does not locate a new text the file no longer has', () => {
    expect(locateEditsInFile({ currentText: before, edits: [{ oldText: 'two', newText: 'TWO' }] })).toBeNull()
  })

  it('never locates a deletion (an empty new text)', () => {
    expect(locateEditsInFile({ currentText: 'one\nthree\n', edits: [{ oldText: 'two\n', newText: '' }] })).toBeNull()
  })

  it('reverses two adjacent edits in any order', () => {
    const currentText: string = 'one\nTWO\nTHREE\nfour\nfive\n'
    const edits = [
      { oldText: 'three', newText: 'THREE' },
      { oldText: 'two', newText: 'TWO' }
    ]

    expect(locateEditsInFile({ currentText, edits })).toEqual({ oldText: before, newText: currentText })
  })

  it('reproduces the old text exactly, so applying the edits again gives the current file', () => {
    const currentText: string = 'alpha\nfunction b() {\n  return 2\n}\nomega\n'
    const edits = [{ oldText: 'function b() {\n  return 1\n}', newText: 'function b() {\n  return 2\n}' }]

    const located = locateEditsInFile({ currentText, edits })

    expect(located?.oldText).toBe('alpha\nfunction b() {\n  return 1\n}\nomega\n')
    expect(located?.oldText.replace(edits[0].oldText, edits[0].newText)).toBe(currentText)
  })

  it('locates edits written with LF in a CRLF file, and answers with LF texts', () => {
    const currentText: string = 'one\r\nTWO\r\nthree\r\n'

    expect(locateEditsInFile({ currentText, edits: [{ oldText: 'two', newText: 'TWO' }] })).toEqual({ oldText: 'one\ntwo\nthree\n', newText: 'one\nTWO\nthree\n' })
  })

  it('does not locate edits whose new texts overlap in the file', () => {
    expect(locateEditsInFile({ currentText: 'abcdef\n', edits: [{ oldText: 'x', newText: 'abcd' }, { oldText: 'y', newText: 'cdef' }] })).toBeNull()
  })
})
