import { describe, expect, it } from 'vitest'
import { parseFenceInfo, type FenceInfo } from '../src/renderer/src/markdown/fenceInfo'

/** 114 §3.2: the text after the opening backticks becomes language, file name, start line and highlighted ranges. */

describe('parseFenceInfo (114 §3.2)', () => {
  it('reads only the lower-cased language when the info string has one word', () => {
    const info: FenceInfo = parseFenceInfo({ text: 'TS' })

    expect(info).toEqual({ text: 'TS', languageName: 'ts', fileName: null, startLine: 1, highlightedLines: [] })
  })

  it('reads the file name when the second word is path-like', () => {
    expect(parseFenceInfo({ text: 'ts src/a.ts' }).fileName).toBe('src/a.ts')
  })

  it('moves a trailing line number from the file name into startLine', () => {
    const info: FenceInfo = parseFenceInfo({ text: 'ts src/a.ts:40' })

    expect(info.fileName).toBe('src/a.ts')
    expect(info.startLine).toBe(40)
  })

  it('reads a quoted title with spaces as the file name', () => {
    const info: FenceInfo = parseFenceInfo({ text: 'ts title="my file.ts"' })

    expect(info.languageName).toBe('ts')
    expect(info.fileName).toBe('my file.ts')
  })

  it('reads ascending highlighted ranges and single lines', () => {
    expect(parseFenceInfo({ text: 'ts {3-5,9}' }).highlightedLines).toEqual([
      { first: 3, last: 5 },
      { first: 9, last: 9 }
    ])
  })

  it('drops the ranges when a range runs backwards', () => {
    expect(parseFenceInfo({ text: 'ts {9-3}' }).highlightedLines).toEqual([])
  })

  it('drops the ranges when a range is not a number', () => {
    expect(parseFenceInfo({ text: 'ts {a}' }).highlightedLines).toEqual([])
  })

  it('drops all ranges when there are more than 100 of them', () => {
    const ranges: string = Array.from({ length: 101 }, (_unused: unknown, index: number): string => String(index * 2 + 1)).join(',')

    expect(parseFenceInfo({ text: `ts {${ranges}}` }).highlightedLines).toEqual([])
  })

  it('keeps start line 1 when the line number is 0 or too large', () => {
    expect(parseFenceInfo({ text: 'ts src/a.ts:0' }).startLine).toBe(1)
    expect(parseFenceInfo({ text: 'ts src/a.ts:99999999' }).startLine).toBe(1)
  })

  it('has no language when the info string is empty', () => {
    expect(parseFenceInfo({ text: '' })).toEqual({ text: '', languageName: null, fileName: null, startLine: 1, highlightedLines: [] })
  })

  it('ignores extra spaces between words', () => {
    const info: FenceInfo = parseFenceInfo({ text: '  py   tools/run.py:7    {2}  ' })

    expect(info.languageName).toBe('py')
    expect(info.fileName).toBe('tools/run.py')
    expect(info.startLine).toBe(7)
    expect(info.highlightedLines).toEqual([{ first: 2, last: 2 }])
  })

  it('keeps a Windows-style path as the file name', () => {
    expect(parseFenceInfo({ text: 'ts C:\\x.ts' }).fileName).toBe('C:\\x.ts')
  })
})
