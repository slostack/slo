import { describe, expect, it } from 'vitest'
import {
  API_KEY_MAX_CHARS,
  AUTHORIZATION_RESPONSE_MAX_CHARS,
  clampSidebarWidthPx,
  DesktopErrorCodeSchema,
  FollowSessionHistoryInputSchema,
  IpcChannel,
  ProviderSignInUpdateSchema,
  RequestSessionSettingsInputSchema,
  SIDEBAR_WIDTH_MAX_PX,
  SIDEBAR_WIDTH_MIN_PX,
  StartProviderSignInInputSchema,
  SubmitAuthorizationResponseInputSchema,
  ToolFileChangeSchema
} from '../src/shared/contract'

/** 113.a.2.3 §5.4: one clamp for the sidebar width, shared by the resizer and the saved preference. */
describe('clampSidebarWidthPx', () => {
  it('raises a width below the minimum to the minimum', () => {
    expect(clampSidebarWidthPx({ widthPx: SIDEBAR_WIDTH_MIN_PX - 50 })).toBe(SIDEBAR_WIDTH_MIN_PX)
  })

  it('lowers a width above the maximum to the maximum', () => {
    expect(clampSidebarWidthPx({ widthPx: SIDEBAR_WIDTH_MAX_PX + 50 })).toBe(SIDEBAR_WIDTH_MAX_PX)
  })

  it('rounds a width inside the range to whole pixels', () => {
    expect(clampSidebarWidthPx({ widthPx: 300.6 })).toBe(301)
  })
})

/** 113.a.2.1 §5.5: the follow carries the revision of the page it continues from, so the helper can detect a rewrite. */
describe('FollowSessionHistoryInputSchema', () => {
  const SESSION_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f61'

  it('keeps the revision of the page the follow continues from', () => {
    const input = FollowSessionHistoryInputSchema.parse({ sessionId: SESSION_ID, afterSequence: 3, revision: '1:2:3:4:5' })

    expect(input).toEqual({ sessionId: SESSION_ID, afterSequence: 3, revision: '1:2:3:4:5' })
  })

  it('accepts a follow without a revision', () => {
    const input = FollowSessionHistoryInputSchema.parse({ sessionId: SESSION_ID, afterSequence: 0 })

    expect(input).toEqual({ sessionId: SESSION_ID, afterSequence: 0 })
  })
})

/** 113.a.2.5 §5.8: a settings request needs a UUID and at least one change. */
describe('RequestSessionSettingsInputSchema', () => {
  const SESSION_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f61'
  const CLIENT_REQUEST_ID: string = '5d1f0c2e-8a7b-4e3d-9c1a-2b3c4d5e6f72'

  it('accepts a model change, a level change, and both', () => {
    for (const change of [{ modelName: 'gpt-5.5' }, { reasoningLevel: 'max' }, { modelName: 'gpt-5.5', reasoningLevel: 'low' }]) {
      expect(RequestSessionSettingsInputSchema.safeParse({ sessionId: SESSION_ID, clientRequestId: CLIENT_REQUEST_ID, ...change }).success).toBe(true)
    }
  })

  it('rejects a request that changes nothing', () => {
    expect(RequestSessionSettingsInputSchema.safeParse({ sessionId: SESSION_ID, clientRequestId: CLIENT_REQUEST_ID }).success).toBe(false)
  })

  it('rejects a client request id that is not a UUID and a level that does not exist', () => {
    expect(RequestSessionSettingsInputSchema.safeParse({ sessionId: SESSION_ID, clientRequestId: 'abc', modelName: 'x' }).success).toBe(false)
    expect(
      RequestSessionSettingsInputSchema.safeParse({ sessionId: SESSION_ID, clientRequestId: CLIENT_REQUEST_ID, reasoningLevel: 'extreme' }).success
    ).toBe(false)
  })

  it('knows the three new settings error codes', () => {
    for (const code of ['model_unavailable', 'reasoning_unsupported', 'settings_request_not_found']) {
      expect(DesktopErrorCodeSchema.safeParse(code).success).toBe(true)
    }
  })
})

/** 113.a.2.8 §9.5: an API key sign-in needs a non-blank key, and a browser or device sign-in never carries one. */
describe('StartProviderSignInInputSchema (113.a.2.8)', () => {
  const ATTEMPT_ID: string = '0b6f3a2e-7c1d-4e5f-8a9b-1c2d3e4f5a6b'

  it('accepts an api key sign-in that carries a key', () => {
    const result = StartProviderSignInInputSchema.safeParse({
      attemptId: ATTEMPT_ID,
      provider: 'kimi_for_coding',
      method: 'api_key',
      apiKey: 'sk-test-key'
    })

    expect(result.success).toBe(true)
  })

  it('accepts a browser or device sign-in that carries no key', () => {
    for (const method of ['browser_authorization', 'device_authorization']) {
      expect(StartProviderSignInInputSchema.safeParse({ attemptId: ATTEMPT_ID, provider: 'openai', method }).success).toBe(true)
    }
  })

  it('rejects an api key sign-in whose key is empty or only whitespace with "API key is required."', () => {
    for (const apiKey of ['', '   ']) {
      const result = StartProviderSignInInputSchema.safeParse({
        attemptId: ATTEMPT_ID,
        provider: 'openrouter',
        method: 'api_key',
        apiKey
      })

      expect(result.success).toBe(false)
      expect(result.error?.issues.map((issue) => issue.message)).toContain('API key is required.')
    }
  })

  it('accepts a key of exactly 4096 characters and rejects one character more', () => {
    const atLimit = StartProviderSignInInputSchema.safeParse({
      attemptId: ATTEMPT_ID,
      provider: 'anthropic',
      method: 'api_key',
      apiKey: 'k'.repeat(API_KEY_MAX_CHARS)
    })
    const overLimit = StartProviderSignInInputSchema.safeParse({
      attemptId: ATTEMPT_ID,
      provider: 'anthropic',
      method: 'api_key',
      apiKey: 'k'.repeat(API_KEY_MAX_CHARS + 1)
    })

    expect(atLimit.success).toBe(true)
    expect(overLimit.success).toBe(false)
  })

  it('rejects an apiKey field on a browser or device sign-in when the extra key is present', () => {
    for (const method of ['browser_authorization', 'device_authorization']) {
      const result = StartProviderSignInInputSchema.safeParse({
        attemptId: ATTEMPT_ID,
        provider: 'openai',
        method,
        apiKey: 'sk-stray-key'
      })

      expect(result.success).toBe(false)
    }
  })

  it('rejects an attempt id that is not a UUID when the id is malformed', () => {
    const result = StartProviderSignInInputSchema.safeParse({
      attemptId: 'attempt-1',
      provider: 'openai',
      method: 'browser_authorization'
    })

    expect(result.success).toBe(false)
  })
})

/** 113.a.2.8 §9.5: a pasted authorization response is bounded and answers one attempt. */
describe('SubmitAuthorizationResponseInputSchema (113.a.2.8)', () => {
  const ATTEMPT_ID: string = '0b6f3a2e-7c1d-4e5f-8a9b-1c2d3e4f5a6b'

  it('accepts a response of 1 to 8192 characters and rejects an empty or oversized one', () => {
    const accepted = SubmitAuthorizationResponseInputSchema.safeParse({
      attemptId: ATTEMPT_ID,
      authorizationResponse: 'a'.repeat(AUTHORIZATION_RESPONSE_MAX_CHARS)
    })
    const empty = SubmitAuthorizationResponseInputSchema.safeParse({ attemptId: ATTEMPT_ID, authorizationResponse: '' })
    const oversized = SubmitAuthorizationResponseInputSchema.safeParse({
      attemptId: ATTEMPT_ID,
      authorizationResponse: 'a'.repeat(AUTHORIZATION_RESPONSE_MAX_CHARS + 1)
    })

    expect(accepted.success).toBe(true)
    expect(empty.success).toBe(false)
    expect(oversized.success).toBe(false)
  })
})

/** 113.a.2.8 §2.3 and §9.5 (A6): main holds the browser authorize URL; the renderer's update type has no field for it. */
describe('ProviderSignInUpdateSchema (113.a.2.8)', () => {
  it('has a page flag and no authorize URL field when the update reaches the renderer', () => {
    expect(Object.keys(ProviderSignInUpdateSchema.shape)).toContain('hasAuthorizationPage')
    expect('authorizationPageUrl' in ProviderSignInUpdateSchema.shape).toBe(false)
  })

  it('knows the provider sign-in error codes and the authorization page code', () => {
    for (const code of [
      'sign_in_in_progress',
      'sign_in_not_found',
      'sign_in_method_unsupported',
      'authorization_response_already_submitted',
      'credential_store_unavailable',
      'authorization_page_unavailable'
    ]) {
      expect(DesktopErrorCodeSchema.safeParse(code).success).toBe(true)
    }
  })
})

/** 113.a.2.8 §9.5: the seven sign-in channels keep the names main and preload register. */
describe('IpcChannel sign-in channels (113.a.2.8)', () => {
  it('names the sign-in channels as the spec does', () => {
    expect(IpcChannel).toMatchObject({
      listProviderAuthentications: 'slo:auth:list',
      startProviderSignIn: 'slo:auth:start',
      submitAuthorizationResponse: 'slo:auth:submit-response',
      cancelProviderSignIn: 'slo:auth:cancel',
      openAuthorizationPage: 'slo:auth:open-page',
      copyAuthorizationLink: 'slo:auth:copy-link',
      providerSignInUpdate: 'slo:auth:update'
    })
  })
})

/** 114 §4.2: the whole edit or write of a tool call, as the renderer receives it. */
describe('ToolFileChangeSchema', () => {
  it('accepts an edit with its pairs and a write with its content', () => {
    const edit: unknown = { operation: 'edit', path: 'src/a.ts', edits: [{ oldText: 'a', newText: 'b' }] }
    const write: unknown = { operation: 'write', path: 'notes.md', content: '' }

    expect(ToolFileChangeSchema.parse(edit)).toEqual(edit)
    expect(ToolFileChangeSchema.parse(write)).toEqual(write)
  })

  it('rejects an edit with no pairs', () => {
    expect(ToolFileChangeSchema.safeParse({ operation: 'edit', path: 'src/a.ts', edits: [] }).success).toBe(false)
  })

  it('rejects an empty path', () => {
    expect(ToolFileChangeSchema.safeParse({ operation: 'write', path: '', content: 'x' }).success).toBe(false)
  })
})
