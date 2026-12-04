import { diffArrays, type ArrayChange } from 'diff'

const LINE_BREAK: RegExp = /\r?\n/

/**
 * Where a 1-based line of `oldText` is in `newText` (114.a.5 §6.6), so a silent reload keeps the caret near the
 * same content. Lines are compared without their carriage return. Unchanged lines shift by the lines inserted
 * and deleted above them; a line inside a changed hunk maps to that hunk's first new line. The result is always
 * a line of `newText` (an empty text has line 1).
 *
 * @param {{ oldText: string; newText: string; line: number }} options - Both texts and the line to map.
 * @returns {number} The mapped 1-based line.
 */
export function mapLineAcrossEdit({ oldText, newText, line }: { readonly oldText: string; readonly newText: string; readonly line: number }): number {
  const newLines: string[] = newText.split(LINE_BREAK)
  const changes: ArrayChange<string>[] = diffArrays(oldText.split(LINE_BREAK), newLines)
  let oldLine: number = 1
  let newLine: number = 1
  for (const change of changes) {
    const isLineInside: boolean = !change.added && line >= oldLine && line < oldLine + change.count
    if (isLineInside) return clampLine({ line: change.removed ? newLine : newLine + (line - oldLine), lineCount: newLines.length })
    if (!change.added) oldLine += change.count
    if (!change.removed) newLine += change.count
  }
  return clampLine({ line: line + (newLine - oldLine), lineCount: newLines.length })
}

function clampLine({ line, lineCount }: { readonly line: number; readonly lineCount: number }): number {
  return Math.min(Math.max(1, line), lineCount)
}
