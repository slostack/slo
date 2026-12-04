import { describe, expect, it } from 'vitest'
import { decodeHelperResult, encodeHelperRequest } from '../src/main/helper/helperContract'

/**
 * 114.b.S §5.1: the settings tab's helper operations convert snake_case ⇄ camelCase only in `helperContract`,
 * with exactly the keys the helper's payload models accept (they forbid extra keys).
 */

const REQUEST_ID: string = '5d1f0c2e-8a7b-4e3d-9c1a-2b3c4d5e6f71'
const REVISION: string = 'a'.repeat(64)
const VERSION_WIRE = { mtime_ns: '1764840000123456789', size_bytes: 12, sha256: 'b'.repeat(64) }
const VERSION = { mtimeNs: '1764840000123456789', sizeBytes: 12, sha256: 'b'.repeat(64) }

function settingWire(overrides: Record<string, unknown>): Record<string, unknown> {
  return {
    name: 'SLO_KB_DIR',
    label: 'Knowledge base folder',
    group: 'Folders',
    description: 'The local knowledge base Slo reads and writes.',
    kind: 'path',
    choices: [],
    default_hint: '$SLO_HOME/KnowledgeBase/KB',
    is_secret: false,
    saved_value: '/kb',
    has_saved_value: true,
    environment_value: null,
    is_set_by_environment: false,
    ...overrides
  }
}

describe('helper contract for saved Slo settings (114.b.S)', () => {
  it('encodes a save with the revision and each change, a removal as null', () => {
    const request = encodeHelperRequest({
      requestId: REQUEST_ID,
      operation: 'slo_settings_write',
      payload: { revision: REVISION, changes: [{ name: 'SLO_KB_DIR', value: '/kb' }, { name: 'SLO_LOG_LEVEL', value: null }] }
    })

    expect(request.payload).toEqual({
      revision: REVISION,
      changes: [
        { name: 'SLO_KB_DIR', value: '/kb' },
        { name: 'SLO_LOG_LEVEL', value: null }
      ]
    })
  })

  it('decodes a settings view into camelCase rows', () => {
    const view = decodeHelperResult({
      operation: 'slo_settings_read',
      payload: {
        settings_file: '/home/me/.slo/settings.json',
        revision: null,
        settings: [settingWire({}), settingWire({ name: 'SLO_OPENROUTER_API_KEY', kind: 'secret', is_secret: true, saved_value: null })]
      }
    })

    expect(view.settingsFile).toBe('/home/me/.slo/settings.json')
    expect(view.revision).toBeNull()
    expect(view.settings[0]).toEqual({
      name: 'SLO_KB_DIR',
      label: 'Knowledge base folder',
      group: 'Folders',
      description: 'The local knowledge base Slo reads and writes.',
      kind: 'path',
      choices: [],
      defaultHint: '$SLO_HOME/KnowledgeBase/KB',
      isSecret: false,
      savedValue: '/kb',
      hasSavedValue: true,
      environmentValue: null,
      isSetByEnvironment: false
    })
    expect(view.settings[1].isSecret).toBe(true)
  })

  it('encodes a reveal by name and decodes the value', () => {
    const request = encodeHelperRequest({ requestId: REQUEST_ID, operation: 'slo_settings_reveal', payload: { name: 'SLO_OPENROUTER_API_KEY' } })
    const revealed = decodeHelperResult({ operation: 'slo_settings_reveal', payload: { name: 'SLO_OPENROUTER_API_KEY', value: 'test-value' } })

    expect(request.payload).toEqual({ name: 'SLO_OPENROUTER_API_KEY' })
    expect(revealed).toBe('test-value')
  })

  it('refuses a setting kind it does not know', () => {
    expect(() =>
      decodeHelperResult({ operation: 'slo_settings_read', payload: { settings_file: '/f', revision: null, settings: [settingWire({ kind: 'colour' })] } })
    ).toThrow()
  })
})

describe('helper contract for user skills (114.b.S)', () => {
  it('decodes the skill list and the created skill', () => {
    const list = decodeHelperResult({
      operation: 'user_skills_list',
      payload: {
        folder: '/home/me/.slo/user_skills',
        skills: [{ slug: 'review', path: 'review/SKILL.md', name: 'review', description: 'Review code.' }],
        truncated: false
      }
    })
    const created = decodeHelperResult({ operation: 'user_skill_create', payload: { path: 'review/SKILL.md', version: VERSION_WIRE } })

    expect(list).toEqual({
      folder: '/home/me/.slo/user_skills',
      skills: [{ slug: 'review', path: 'review/SKILL.md', name: 'review', description: 'Review code.' }],
      truncated: false
    })
    expect(created).toEqual({ path: 'review/SKILL.md', version: VERSION })
  })

  it('encodes the editor operations without a session id', () => {
    const encode = (frame: { readonly payload: Record<string, unknown> }): Record<string, unknown> => frame.payload

    expect(encode(encodeHelperRequest({ requestId: REQUEST_ID, operation: 'user_skill_create', payload: { slug: 'review', description: 'Review code.' } }))).toEqual({
      slug: 'review',
      description: 'Review code.'
    })
    expect(encode(encodeHelperRequest({ requestId: REQUEST_ID, operation: 'user_skills_stat', payload: { paths: ['review/SKILL.md'] } }))).toEqual({
      paths: ['review/SKILL.md']
    })
    expect(encode(encodeHelperRequest({ requestId: REQUEST_ID, operation: 'user_skills_list_directory', payload: { directory: '' } }))).toEqual({ directory: '' })
    expect(encode(encodeHelperRequest({ requestId: REQUEST_ID, operation: 'user_skills_list_files', payload: {} }))).toEqual({})
    expect(
      encode(encodeHelperRequest({ requestId: REQUEST_ID, operation: 'user_skills_read', payload: { path: 'review/SKILL.md', offsetBytes: 0, maxBytes: 786_432 } }))
    ).toEqual({ path: 'review/SKILL.md', offset_bytes: 0, max_bytes: 786_432 })
    expect(
      encode(
        encodeHelperRequest({
          requestId: REQUEST_ID,
          operation: 'user_skills_write',
          payload: { path: 'review/SKILL.md', contentBase64: 'eAo=', precondition: 'version_matches', expectedVersion: VERSION }
        })
      )
    ).toEqual({ path: 'review/SKILL.md', content_base64: 'eAo=', precondition: 'version_matches', expected_version: VERSION_WIRE })
  })

  it('decodes the editor operations like their workspace twins', () => {
    const chunk = decodeHelperResult({
      operation: 'user_skills_read',
      payload: {
        path: 'review/SKILL.md',
        version: VERSION_WIRE,
        total_bytes: 12,
        offset_bytes: 0,
        chunk_base64: 'IyBSZXZpZXcK',
        is_last: true,
        is_binary: false,
        read_only_reason: null,
        line_ending: 'lf'
      }
    })
    const written = decodeHelperResult({ operation: 'user_skills_write', payload: { path: 'review/SKILL.md', version: VERSION_WIRE } })

    expect(chunk.version).toEqual(VERSION)
    expect(chunk.isLast).toBe(true)
    expect(written).toEqual({ path: 'review/SKILL.md', version: VERSION })
  })
})

describe('helper contract for the SLO.md tabs (114.b.S2)', () => {
  it('decodes the instruction list into camelCase documents', () => {
    const list = decodeHelperResult({
      operation: 'slo_instructions_list',
      payload: {
        folder: '/home/me/.slo',
        documents: [
          { path: 'SLO.md', role: 'global', exists: true },
          { path: 'ALWAYS_FOLLOW.md', role: 'always_follow', exists: false }
        ]
      }
    })

    expect(list).toEqual({
      folder: '/home/me/.slo',
      documents: [
        { path: 'SLO.md', role: 'global', exists: true },
        { path: 'ALWAYS_FOLLOW.md', role: 'always_follow', exists: false }
      ]
    })
  })

  it('refuses a document the tabs do not know', () => {
    expect(() =>
      decodeHelperResult({ operation: 'slo_instructions_list', payload: { folder: '/home/me/.slo', documents: [{ path: 'settings.json', role: 'global', exists: true }] } })
    ).toThrow()
  })

  it('encodes the editor operations without a session id and decodes them like their workspace twins', () => {
    const encode = (request: { readonly payload: unknown }): unknown => request.payload
    expect(encode(encodeHelperRequest({ requestId: REQUEST_ID, operation: 'slo_instructions_stat', payload: { paths: ['SLO.md'] } }))).toEqual({ paths: ['SLO.md'] })
    expect(
      encode(encodeHelperRequest({ requestId: REQUEST_ID, operation: 'slo_instructions_read', payload: { path: 'ALWAYS_FOLLOW.md', offsetBytes: 0, maxBytes: 786_432 } }))
    ).toEqual({ path: 'ALWAYS_FOLLOW.md', offset_bytes: 0, max_bytes: 786_432 })
    expect(
      encode(
        encodeHelperRequest({
          requestId: REQUEST_ID,
          operation: 'slo_instructions_write',
          payload: { path: 'SLO.md', contentBase64: '', precondition: 'must_not_exist' }
        })
      )
    ).toEqual({ path: 'SLO.md', content_base64: '', precondition: 'must_not_exist' })
    expect(decodeHelperResult({ operation: 'slo_instructions_write', payload: { path: 'SLO.md', version: VERSION_WIRE } })).toEqual({ path: 'SLO.md', version: VERSION })
  })
})
