/**
 * Edit-row context (114.a.6 §6.7): an `edit` tool call carries only its replacement pairs, so its diff has no line
 * numbers. When the file as it is now still holds every new text exactly once, the edits can be reversed to rebuild
 * the whole old file, and the row can show a whole-file diff with real line numbers and unchanged lines.
 *
 * Pure. Best effort: any doubt answers null, and the row keeps its fragment diff.
 */

/** One replacement of an `edit` call. */
export interface EditPair {
  readonly oldText: string
  readonly newText: string
}

/** The whole file before and after the edits, with LF line breaks. */
export interface LocatedEdit {
  readonly oldText: string
  readonly newText: string
}

interface PlacedEdit {
  readonly pair: EditPair
  /** Offset of the pair's new text in the current file. */
  readonly start: number
}

/**
 * Find each edit in the current file and rebuild the file as it was before them.
 *
 * Every `newText` must occur exactly once (an empty one, a deletion, can never be located), the occurrences must not
 * overlap, and the rebuilt old file must hold each `oldText` where the reversal put it. CRLF in the file is read as
 * LF: the edit tool reads with universal newlines, and the diff view shows LF.
 *
 * @param {{ currentText: string; edits: readonly EditPair[] }} options - The file's text now, and the call's pairs.
 * @returns {LocatedEdit | null} The old and new whole texts, or null when any pair is missing or ambiguous.
 */
export function locateEditsInFile({ currentText, edits }: { readonly currentText: string; readonly edits: readonly EditPair[] }): LocatedEdit | null {
  const newText: string = currentText.replace(/\r\n/g, '\n')
  const placed: PlacedEdit[] = []
  for (const pair of edits) {
    const start: number | null = uniqueOffsetOf({ haystack: newText, needle: pair.newText })
    if (start === null) return null
    placed.push({ pair, start })
  }
  placed.sort((left: PlacedEdit, right: PlacedEdit): number => left.start - right.start)
  if (placed.some((edit: PlacedEdit, index: number): boolean => index > 0 && edit.start < placed[index - 1].start + placed[index - 1].pair.newText.length)) return null
  const oldText: string = reverseEdits({ newText, placed })
  return holdsEveryOldText({ oldText, placed }) ? { oldText, newText } : null
}

/** The only offset of `needle`, or null when it is empty, missing or found more than once. */
function uniqueOffsetOf({ haystack, needle }: { readonly haystack: string; readonly needle: string }): number | null {
  if (needle === '') return null
  const first: number = haystack.indexOf(needle)
  if (first < 0 || haystack.indexOf(needle, first + 1) >= 0) return null
  return first
}

/** Replaces each new text with its old text, from the end of the file to the start, so earlier offsets stay valid. */
function reverseEdits({ newText, placed }: { readonly newText: string; readonly placed: readonly PlacedEdit[] }): string {
  return [...placed]
    .reverse()
    .reduce((text: string, { pair, start }: PlacedEdit): string => text.slice(0, start) + pair.oldText + text.slice(start + pair.newText.length), newText)
}

/** Each old text sits in the rebuilt file at its new text's offset, shifted by the length changes of the edits before it. */
function holdsEveryOldText({ oldText, placed }: { readonly oldText: string; readonly placed: readonly PlacedEdit[] }): boolean {
  let shift: number = 0
  for (const { pair, start } of placed) {
    const oldStart: number = start + shift
    if (oldText.slice(oldStart, oldStart + pair.oldText.length) !== pair.oldText) return false
    shift += pair.oldText.length - pair.newText.length
  }
  return true
}
