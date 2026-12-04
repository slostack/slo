import { describe, expect, it } from 'vitest'
import { MAX_DIFF_LINES, toUnifiedText, type DiffDocument, type DiffFile, type DiffLine } from '../src/renderer/src/markdown/diff/diffDocument'
import { diffFromTexts } from '../src/renderer/src/markdown/diff/diffFromTexts'
import { diffFromToolChange } from '../src/renderer/src/markdown/diff/diffFromToolChange'
import { diffFromUnified } from '../src/renderer/src/markdown/diff/diffFromUnified'

/** 114 §4.2: every source of a diff becomes the one `DiffDocument` the renderer draws. */

function onlyFile({ document }: { readonly document: DiffDocument }): DiffFile {
  expect(document.files).toHaveLength(1)
  return document.files[0]
}

function linesOf({ file }: { readonly file: DiffFile }): DiffLine[] {
  return file.hunks.flatMap((hunk) => [...hunk.lines])
}

/** `kind:old:new:text` per line, so a whole hunk reads as one array. */
function lineRows({ file }: { readonly file: DiffFile }): string[] {
  return linesOf({ file }).map((line: DiffLine): string => `${line.kind}:${line.oldNumber ?? '-'}:${line.newNumber ?? '-'}:${line.text}`)
}

const APP_DIFF: string = [
  'diff --git a/src/app.ts b/src/app.ts',
  'index 1111111..2222222 100644',
  '--- a/src/app.ts',
  '+++ b/src/app.ts',
  '@@ -1,3 +1,3 @@',
  ' const keep = 1',
  '-const value = 1',
  '+const value = 42',
  ' export {}'
].join('\n')

describe('diffFromUnified', () => {
  it('WHEN one file is changed THEN its hunk keeps the heading, numbers, counts and the language of its extension', () => {
    const document: DiffDocument = diffFromUnified({ source: APP_DIFF, defaultLanguageName: null })

    const file: DiffFile = onlyFile({ document })
    expect(document.origin).toBe('fence')
    expect(file).toMatchObject({ path: 'src/app.ts', oldPath: 'src/app.ts', status: 'modified', languageName: 'typescript', addedCount: 1, removedCount: 1, fullText: null })
    expect(file.hunks[0].heading).toBe('@@ -1,3 +1,3 @@')
    expect(lineRows({ file })).toEqual(['ctx:1:1:const keep = 1', 'del:2:-:const value = 1', 'add:-:2:const value = 42', 'ctx:3:3:export {}'])
  })

  it('WHEN two files are changed THEN each is its own file', () => {
    const document: DiffDocument = diffFromUnified({ source: APP_DIFF + '\n' + APP_DIFF.replace(/app\.ts/g, 'b.py'), defaultLanguageName: null })

    expect(document.files.map((file: DiffFile) => [file.path, file.languageName])).toEqual([
      ['src/app.ts', 'typescript'],
      ['src/b.py', 'python']
    ])
  })

  it('WHEN a file is renamed without changes THEN it is a rename with both paths and no hunks', () => {
    const document: DiffDocument = diffFromUnified({
      source: ['diff --git a/old/name.ts b/new/name.ts', 'similarity index 100%', 'rename from old/name.ts', 'rename to new/name.ts'].join('\n'),
      defaultLanguageName: null
    })

    expect(onlyFile({ document })).toMatchObject({ status: 'renamed', oldPath: 'old/name.ts', path: 'new/name.ts', hunks: [] })
  })

  it('WHEN a binary file changed THEN it is a binary file with no hunks', () => {
    const document: DiffDocument = diffFromUnified({
      source: ['diff --git a/logo.png b/logo.png', 'index 1..2 100644', 'Binary files a/logo.png and b/logo.png differ'].join('\n'),
      defaultLanguageName: null
    })

    expect(onlyFile({ document })).toMatchObject({ status: 'binary', path: 'logo.png', hunks: [] })
  })

  it('WHEN a file is deleted THEN it is named by its old path and every line is removed', () => {
    const document: DiffDocument = diffFromUnified({
      source: ['diff --git a/gone.ts b/gone.ts', 'deleted file mode 100644', '--- a/gone.ts', '+++ /dev/null', '@@ -1,2 +0,0 @@', '-a', '-b'].join('\n'),
      defaultLanguageName: null
    })

    expect(onlyFile({ document })).toMatchObject({ status: 'deleted', path: 'gone.ts', removedCount: 2, addedCount: 0 })
  })

  it('WHEN a file is added THEN its status is added', () => {
    const document: DiffDocument = diffFromUnified({
      source: ['--- /dev/null', '+++ b/new.ts', '@@ -0,0 +1 @@', '+a'].join('\n'),
      defaultLanguageName: null
    })

    expect(onlyFile({ document })).toMatchObject({ status: 'added', path: 'new.ts', oldPath: null })
  })

  it('WHEN a hunk ends without a final newline THEN a note line says so', () => {
    const document: DiffDocument = diffFromUnified({ source: ['@@ -1 +1 @@', '-old', '\\ No newline at end of file', '+new'].join('\n'), defaultLanguageName: null })

    expect(lineRows({ file: onlyFile({ document }) })).toEqual(['del:1:-:old', 'note:-:-:No newline at end of file', 'add:-:1:new'])
  })

  it('WHEN removed lines come back unchanged right after THEN the file changed only its line endings (114.b.D)', () => {
    const document: DiffDocument = diffFromUnified({ source: ['@@ -1,2 +1,2 @@', '-a\r', '-b\r', '+a', '+b', ' c'].join('\n'), defaultLanguageName: null })

    expect(onlyFile({ document }).lineEndingNote).toBe('line_endings_changed')
  })

  it('WHEN a line moves to another hunk or its text changes THEN it is a real change, not line endings', () => {
    const moved: DiffDocument = diffFromUnified({ source: ['@@ -1 +0,0 @@', '-a', '@@ -9,0 +9 @@', '+a'].join('\n'), defaultLanguageName: null })
    const edited: DiffDocument = diffFromUnified({ source: ['@@ -1 +1 @@', '-a', '+b'].join('\n'), defaultLanguageName: null })
    const added: DiffDocument = diffFromUnified({ source: ['@@ -0,0 +1 @@', '+a'].join('\n'), defaultLanguageName: null })
    const blankRemoved: DiffDocument = diffFromUnified({ source: ['@@ -1,2 +1 @@', ' a', '-'].join('\n'), defaultLanguageName: null })

    expect([moved, edited, added, blankRemoved].map((document: DiffDocument) => onlyFile({ document }).lineEndingNote)).toEqual([null, null, null, null])
  })

  it('WHEN the path names no known language THEN the fence word is the language', () => {
    const document: DiffDocument = diffFromUnified({ source: ['--- a/run.zzz', '+++ b/run.zzz', '@@ -0,0 +1 @@', '+def run():'].join('\n'), defaultLanguageName: 'python' })

    expect(onlyFile({ document }).languageName).toBe('python')
  })

  it('WHEN the diff has more than 5,000 lines THEN the first 5,000 are kept and the truncation names its reason', () => {
    const source: string = Array.from({ length: MAX_DIFF_LINES + 1 }, (_: unknown, index: number): string => `+line ${index}`).join('\n')

    const document: DiffDocument = diffFromUnified({ source, defaultLanguageName: null })

    expect(document.truncation).toEqual({ shownLines: MAX_DIFF_LINES, totalLines: MAX_DIFF_LINES + 1, reason: 'lines' })
    expect(linesOf({ file: onlyFile({ document }) })).toHaveLength(MAX_DIFF_LINES)
  })

  it('WHEN a fence is copied THEN the unified text is the original text without carriage returns', () => {
    const document: DiffDocument = diffFromUnified({ source: APP_DIFF.replace(/\n/g, '\r\n'), defaultLanguageName: null })

    expect(toUnifiedText({ document })).toBe(APP_DIFF)
  })
})

describe('diffFromTexts', () => {
  const OLD_TEXT: string = Array.from({ length: 30 }, (_: unknown, index: number): string => `line ${index + 1}`).join('\n') + '\n'

  it('WHEN one line in the middle changed THEN the hunk has three context lines each side and the rest is folded', () => {
    const newText: string = OLD_TEXT.replace('line 15\n', 'line fifteen\n')

    const file: DiffFile = onlyFile({ document: diffFromTexts({ path: 'notes.txt', oldText: OLD_TEXT, newText }) })

    expect(file.hunks).toHaveLength(1)
    expect(lineRows({ file })).toEqual([
      'ctx:12:12:line 12',
      'ctx:13:13:line 13',
      'ctx:14:14:line 14',
      'del:15:-:line 15',
      'add:-:15:line fifteen',
      'ctx:16:16:line 16',
      'ctx:17:17:line 17',
      'ctx:18:18:line 18'
    ])
    expect(file.hunks[0].foldedBefore).toEqual({ firstOldLine: 1, firstNewLine: 1, lineCount: 11 })
    expect(file.foldedAfter).toEqual({ firstOldLine: 19, firstNewLine: 19, lineCount: 12 })
    expect(file.fullText).toEqual({ oldText: OLD_TEXT, newText })
  })

  it('WHEN two changes are far apart THEN they are two hunks with the unchanged run between them folded', () => {
    const newText: string = OLD_TEXT.replace('line 2\n', 'line two\n').replace('line 28\n', 'line twenty-eight\n')

    const file: DiffFile = onlyFile({ document: diffFromTexts({ path: 'notes.txt', oldText: OLD_TEXT, newText }) })

    expect(file.hunks).toHaveLength(2)
    expect(file.hunks[0].foldedBefore).toBeNull()
    expect(file.hunks[1].foldedBefore).toEqual({ firstOldLine: 6, firstNewLine: 6, lineCount: 19 })
    expect(file.foldedAfter).toBeNull()
  })

  it('WHEN the texts use CRLF THEN lines are compared without carriage returns', () => {
    const newText: string = OLD_TEXT.replace('line 15\n', 'line fifteen\n').replace(/\n/g, '\r\n')

    const file: DiffFile = onlyFile({ document: diffFromTexts({ path: 'notes.txt', oldText: OLD_TEXT.replace(/\n/g, '\r\n'), newText }) })

    expect(file.addedCount).toBe(1)
    expect(linesOf({ file }).every((line: DiffLine): boolean => !line.text.includes('\r'))).toBe(true)
    expect(file.lineEndingNote).toBeNull()
  })

  it('WHEN only line endings changed THEN the file has no hunks and says so', () => {
    const file: DiffFile = onlyFile({ document: diffFromTexts({ path: 'notes.txt', oldText: OLD_TEXT, newText: OLD_TEXT.replace(/\n/g, '\r\n') }) })

    expect(file).toMatchObject({ hunks: [], lineEndingNote: 'line_endings_changed', addedCount: 0, removedCount: 0 })
  })
})

describe('diffFromToolChange', () => {
  it('WHEN an edit has two pairs THEN each pair is one labelled hunk with no line numbers', () => {
    const document: DiffDocument = diffFromToolChange({
      change: {
        operation: 'edit',
        path: 'src/session.py',
        edits: [
          { oldText: 'a = 1\nb = 2\n', newText: 'a = 1\nb = 3\n' },
          { oldText: 'return a', newText: 'return b' }
        ]
      }
    })

    const file: DiffFile = onlyFile({ document })
    expect(document.origin).toBe('tool_edit')
    expect(file).toMatchObject({ path: 'src/session.py', status: 'modified', languageName: 'python', addedCount: 2, removedCount: 2, fullText: null })
    expect(file.hunks.map((hunk) => hunk.heading)).toEqual(['edit 1 of 2', 'edit 2 of 2'])
    expect(lineRows({ file })).toEqual(['ctx:-:-:a = 1', 'del:-:-:b = 2', 'add:-:-:b = 3', 'del:-:-:return a', 'add:-:-:return b'])
  })

  it('WHEN a write creates a file THEN every line is added and numbered from 1', () => {
    const document: DiffDocument = diffFromToolChange({ change: { operation: 'write', path: 'new.ts', content: 'one\ntwo\nthree\n' } })

    const file: DiffFile = onlyFile({ document })
    expect(document.origin).toBe('tool_write')
    expect(file).toMatchObject({ status: 'added', addedCount: 3, removedCount: 0, fullText: { oldText: null, newText: 'one\ntwo\nthree\n' } })
    expect(lineRows({ file })).toEqual(['add:-:1:one', 'add:-:2:two', 'add:-:3:three'])
  })

  it('WHEN a write creates an empty file THEN the file is added with no hunks', () => {
    const file: DiffFile = onlyFile({ document: diffFromToolChange({ change: { operation: 'write', path: 'empty.txt', content: '' } }) })

    expect(file).toMatchObject({ status: 'added', hunks: [], addedCount: 0 })
  })

  it('WHEN a write has more than 5,000 lines THEN the first 5,000 are kept and the document says it is truncated', () => {
    const content: string = Array.from({ length: MAX_DIFF_LINES + 10 }, (_: unknown, index: number): string => `l${index}`).join('\n')

    const document: DiffDocument = diffFromToolChange({ change: { operation: 'write', path: 'big.txt', content } })

    expect(linesOf({ file: onlyFile({ document }) })).toHaveLength(MAX_DIFF_LINES)
    expect(document.truncation).toEqual({ shownLines: MAX_DIFF_LINES, totalLines: MAX_DIFF_LINES + 10, reason: 'lines' })
  })

  it('WHEN an edit is copied THEN the unified text names the file and labels each pair', () => {
    const document: DiffDocument = diffFromToolChange({ change: { operation: 'edit', path: 'a.py', edits: [{ oldText: 'x', newText: 'y' }] } })

    expect(toUnifiedText({ document })).toBe(['--- a/a.py', '+++ b/a.py', '@@ edit 1 of 1 @@', '-x', '+y'].join('\n'))
  })
})
