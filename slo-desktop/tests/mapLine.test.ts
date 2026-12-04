import { describe, expect, it } from 'vitest'
import { mapLineAcrossEdit } from '../src/renderer/src/editor/mapLine'

/** 114.a.5 §6.6: a silent reload keeps the caret near the same content. */

const TEN_LINES: string = Array.from({ length: 10 }, (_unused: unknown, index: number) => `line ${index + 1}`).join('\n')

function linesOf(text: string): string[] {
  return text.split('\n')
}

describe('mapLineAcrossEdit (114.a.5)', () => {
  it('moves down by the lines inserted above', () => {
    const newText: string = ['inserted a', 'inserted b', TEN_LINES].join('\n')

    expect(mapLineAcrossEdit({ oldText: TEN_LINES, newText, line: 6 })).toBe(8)
  })

  it('moves up by the lines deleted above', () => {
    const newText: string = linesOf(TEN_LINES).filter((line: string) => line !== 'line 2').join('\n')

    expect(mapLineAcrossEdit({ oldText: TEN_LINES, newText, line: 6 })).toBe(5)
  })

  it('stays put when the change is below', () => {
    const newText: string = `${TEN_LINES}\nappended`

    expect(mapLineAcrossEdit({ oldText: TEN_LINES, newText, line: 4 })).toBe(4)
  })

  it('maps a line inside a changed hunk to the first new line of that hunk', () => {
    const lines: string[] = linesOf(TEN_LINES)
    const newText: string = [...lines.slice(0, 4), 'new 5', 'new 6', 'new 7', ...lines.slice(7)].join('\n')

    expect(mapLineAcrossEdit({ oldText: TEN_LINES, newText, line: 6 })).toBe(5)
  })

  it('maps into an empty file, and out of one, at line 1', () => {
    expect(mapLineAcrossEdit({ oldText: TEN_LINES, newText: '', line: 7 })).toBe(1)
    expect(mapLineAcrossEdit({ oldText: '', newText: TEN_LINES, line: 1 })).toBe(1)
  })

  it('treats CRLF and LF lines as equal', () => {
    const crlf: string = TEN_LINES.replace(/\n/g, '\r\n')
    const newText: string = `inserted\n${TEN_LINES}`

    expect(mapLineAcrossEdit({ oldText: crlf, newText, line: 3 })).toBe(4)
  })

  it('keeps a line past the end of the new text inside it', () => {
    const newText: string = linesOf(TEN_LINES).slice(0, 3).join('\n')

    expect(mapLineAcrossEdit({ oldText: TEN_LINES, newText, line: 10 })).toBe(3)
  })
})
