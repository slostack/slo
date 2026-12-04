import { createHash } from 'node:crypto'
import { describe, expect, it } from 'vitest'
import type { FileStamp, FileVersion, WorkspaceFile } from '../src/shared/contract'
import { EditorDocument, type DiskReadOutcome, type WritePlan } from '../src/renderer/src/editor/editorDocument'

/**
 * 114.a.5 §6.6: one file's state machine. Callers tell the document what happened (an edit, a save request, a disk
 * observation, a conflict choice) and read the status it exposes; they never compute a transition themselves.
 */

/** A version derived from the text alone, like the scripted bridge's: other text, other stamp and hash. */
function scriptedVersionOf({ text }: { readonly text: string }): FileVersion {
  const sha256: string = createHash('sha256').update(text, 'utf8').digest('hex')
  return { mtimeNs: String(BigInt(`0x${sha256.slice(0, 12)}`)), sizeBytes: Buffer.byteLength(text), sha256 }
}

const LOADED_TEXT: string = 'const a = 1\n'
const LOADED: FileVersion = scriptedVersionOf({ text: LOADED_TEXT })

function fileWith({ text, isEditable = true }: { readonly text: string; readonly isEditable?: boolean }): WorkspaceFile {
  const version: FileVersion = scriptedVersionOf({ text })
  return {
    path: 'src/a.ts',
    text,
    version,
    totalBytes: version.sizeBytes,
    isEditable,
    readOnlyReason: isEditable ? null : 'over_edit_limit',
    lineEnding: 'lf'
  }
}

function stampOf(version: FileVersion): FileStamp {
  return { mtimeNs: version.mtimeNs, sizeBytes: version.sizeBytes }
}

function openDocument({ isEditable = true }: { readonly isEditable?: boolean } = {}): EditorDocument {
  return new EditorDocument({ documentId: 'w:src/a.ts', file: { ...fileWith({ text: LOADED_TEXT }), isEditable }, contentVersion: 1 })
}

function dirtyDocument(): EditorDocument {
  const document: EditorDocument = openDocument()
  document.contentChanged({ contentVersion: 2 })
  return document
}

describe('EditorDocument edits (114.a.5 §6.6)', () => {
  it('opens clean and becomes dirty on an edit', () => {
    const document: EditorDocument = openDocument()
    expect(document.status).toEqual({ kind: 'clean' })

    document.contentChanged({ contentVersion: 2 })

    expect(document.status).toEqual({ kind: 'dirty' })
    expect(document.hasUnsavedChanges).toBe(true)
  })

  it('is clean again after an undo back to the saved text', () => {
    const document: EditorDocument = dirtyDocument()

    document.contentChanged({ contentVersion: 1 })

    expect(document.status).toEqual({ kind: 'clean' })
  })
})

describe('EditorDocument save (114.a.5 §6.6)', () => {
  it('saves a dirty document against the version it loaded, then stores the new version', () => {
    const document: EditorDocument = dirtyDocument()

    const plan: WritePlan | null = document.beginSave()
    expect(plan).toEqual({ precondition: 'version_matches', expectedVersion: LOADED })
    expect(document.status).toEqual({ kind: 'saving' })
    const saved: FileVersion = scriptedVersionOf({ text: 'const a = 2\n' })
    document.saveSucceeded({ version: saved, contentVersion: 2 })

    expect(document.status).toEqual({ kind: 'clean' })
    expect(document.version).toEqual(saved)
  })

  it('stays dirty when the user typed while the save was on its way', () => {
    const document: EditorDocument = dirtyDocument()
    document.beginSave()

    document.contentChanged({ contentVersion: 3 })
    document.saveSucceeded({ version: scriptedVersionOf({ text: 'x' }), contentVersion: 2 })

    expect(document.status).toEqual({ kind: 'dirty' })
  })

  it('does nothing for a read-only, a clean or a saving document', () => {
    const readOnly: EditorDocument = openDocument({ isEditable: false })
    const clean: EditorDocument = openDocument()
    const saving: EditorDocument = dirtyDocument()
    saving.beginSave()

    expect(readOnly.beginSave()).toBeNull()
    expect(clean.beginSave()).toBeNull()
    expect(saving.beginSave()).toBeNull()
  })

  it('turns file_changed into a conflict that names the disk version', () => {
    const document: EditorDocument = dirtyDocument()
    document.beginSave()
    const agentFile: WorkspaceFile = fileWith({ text: 'const agent = 1\n' })

    document.conflictFound({ disk: agentFile })

    expect(document.status).toEqual({ kind: 'conflict', diskVersion: agentFile.version })
    expect(document.conflictDiskFile()).toEqual(agentFile)
  })

  it('keeps the buffer on any other failure, and lets the user edit and save again', () => {
    const document: EditorDocument = dirtyDocument()
    document.beginSave()

    document.saveFailed({ message: 'Could not save a.ts: disk full' })
    expect(document.status).toEqual({ kind: 'failed', message: 'Could not save a.ts: disk full' })
    expect(document.hasUnsavedChanges).toBe(true)
    document.contentChanged({ contentVersion: 3 })

    expect(document.status).toEqual({ kind: 'dirty' })
    expect(document.beginSave()).toEqual({ precondition: 'version_matches', expectedVersion: LOADED })
  })

  it('never saves over a conflict: ⌘S does nothing until the user chooses', () => {
    const document: EditorDocument = dirtyDocument()
    document.conflictFound({ disk: fileWith({ text: 'agent\n' }) })

    expect(document.beginSave()).toBeNull()
  })
})

describe('EditorDocument conflicts (114.a.5 §6.6)', () => {
  it('Overwrite writes against the disk version the banner named', () => {
    const document: EditorDocument = dirtyDocument()
    const agentFile: WorkspaceFile = fileWith({ text: 'agent\n' })
    document.conflictFound({ disk: agentFile })

    const plan: WritePlan | null = document.beginOverwrite()

    expect(plan).toEqual({ precondition: 'version_matches', expectedVersion: agentFile.version })
    expect(document.status).toEqual({ kind: 'saving' })
  })

  it('Overwrite after a second agent edit is a new conflict, never a silent loss', () => {
    const document: EditorDocument = dirtyDocument()
    document.conflictFound({ disk: fileWith({ text: 'agent 1\n' }) })
    document.beginOverwrite()
    const secondEdit: WorkspaceFile = fileWith({ text: 'agent 2\n' })

    document.conflictFound({ disk: secondEdit })

    expect(document.status).toEqual({ kind: 'conflict', diskVersion: secondEdit.version })
  })

  it('Reload takes the disk text and version and is clean', () => {
    const document: EditorDocument = dirtyDocument()
    const agentFile: WorkspaceFile = fileWith({ text: 'agent\n' })
    document.conflictFound({ disk: agentFile })

    document.reloaded({ file: agentFile, contentVersion: 7 })

    expect(document.status).toEqual({ kind: 'clean' })
    expect(document.version).toEqual(agentFile.version)
    expect(document.conflictDiskFile()).toBeNull()
  })

  it('a deleted file can be kept: the buffer stays dirty and the next save recreates it', () => {
    const document: EditorDocument = dirtyDocument()
    document.conflictFound({ disk: 'deleted' })
    expect(document.status).toEqual({ kind: 'conflict', diskVersion: 'deleted' })
    expect(document.beginOverwrite()).toEqual({ precondition: 'must_not_exist' })
    document.conflictFound({ disk: 'deleted' })

    document.keepBuffer()

    expect(document.status).toEqual({ kind: 'dirty' })
    expect(document.beginSave()).toEqual({ precondition: 'must_not_exist' })
  })
})

describe('EditorDocument disk observations (114.a.5 §6.6)', () => {
  it('ignores a stamp equal to its version, and a stamp answered for an older version', () => {
    const document: EditorDocument = openDocument()
    const sentFor: FileVersion = document.version
    document.contentChanged({ contentVersion: 2 })
    document.beginSave()
    document.saveSucceeded({ version: scriptedVersionOf({ text: 'saved\n' }), contentVersion: 2 })

    expect(openDocument().stampObserved({ stamp: stampOf(LOADED), versionAtSend: LOADED })).toBe('none')
    expect(document.stampObserved({ stamp: stampOf(scriptedVersionOf({ text: 'other' })), versionAtSend: sentFor })).toBe('none')
  })

  it('asks for a read when the stamp differs', () => {
    const document: EditorDocument = openDocument()

    expect(document.stampObserved({ stamp: stampOf(scriptedVersionOf({ text: 'agent\n' })), versionAtSend: LOADED })).toBe('read')
  })

  it('reloads a clean document from the read', () => {
    const document: EditorDocument = openDocument()
    const agentFile: WorkspaceFile = fileWith({ text: 'agent\n' })

    const outcome: DiskReadOutcome = document.diskRead({ file: agentFile, versionAtSend: LOADED })

    expect(outcome).toEqual({ kind: 'reload', file: agentFile })
  })

  it('turns a read into a conflict when the user typed meanwhile', () => {
    const document: EditorDocument = openDocument()
    document.contentChanged({ contentVersion: 2 })
    const agentFile: WorkspaceFile = fileWith({ text: 'agent\n' })

    const outcome: DiskReadOutcome = document.diskRead({ file: agentFile, versionAtSend: LOADED })

    expect(outcome).toEqual({ kind: 'none' })
    expect(document.status).toEqual({ kind: 'conflict', diskVersion: agentFile.version })
  })

  it('adopts a new stamp with equal bytes (a touch) without any reload or conflict', () => {
    const document: EditorDocument = dirtyDocument()
    const touched: WorkspaceFile = { ...fileWith({ text: LOADED_TEXT }), version: { ...LOADED, mtimeNs: '99' } }

    const outcome: DiskReadOutcome = document.diskRead({ file: touched, versionAtSend: LOADED })

    expect(outcome).toEqual({ kind: 'none' })
    expect(document.status).toEqual({ kind: 'dirty' })
    expect(document.version.mtimeNs).toBe('99')
  })

  it('shows the deleted banner for a file gone from disk', () => {
    const document: EditorDocument = openDocument()

    expect(document.stampObserved({ stamp: 'deleted', versionAtSend: LOADED })).toBe('none')
    expect(document.status).toEqual({ kind: 'conflict', diskVersion: 'deleted' })
  })

  it('ignores the disk while a save is on its way', () => {
    const document: EditorDocument = dirtyDocument()
    document.beginSave()

    expect(document.stampObserved({ stamp: 'deleted', versionAtSend: LOADED })).toBe('none')
    expect(document.diskRead({ file: fileWith({ text: 'agent\n' }), versionAtSend: LOADED })).toEqual({ kind: 'none' })
    expect(document.status).toEqual({ kind: 'saving' })
  })
})
