import { describe, expect, it, vi } from 'vitest'
import { decodeHelperResult, encodeHelperRequest, parseHelperFrame } from '../src/main/helper/helperContract'

const SESSION_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f61'
const REQUEST_ID: string = '5d1f0c2e-8a7b-4e3d-9c1a-2b3c4d5e6f71'

/** 113.a.2.1 §6.1: the follow request carries the page revision in snake_case, or null when there is none. */
describe('encodeHelperRequest for follow_session_history', () => {
  it('writes the revision of the page the follow continues from', () => {
    const frame = encodeHelperRequest({
      requestId: REQUEST_ID,
      operation: 'follow_session_history',
      payload: { sessionId: SESSION_ID, afterSequence: 3, revision: '1:2:3:4:5' }
    })

    expect(frame.payload).toEqual({ session_id: SESSION_ID, after_sequence: 3, revision: '1:2:3:4:5' })
  })

  it('writes a null revision when the follow has no page revision', () => {
    const frame = encodeHelperRequest({
      requestId: REQUEST_ID,
      operation: 'follow_session_history',
      payload: { sessionId: SESSION_ID, afterSequence: 0 }
    })

    expect(frame.payload).toEqual({ session_id: SESSION_ID, after_sequence: 0, revision: null })
  })
})

/** 113.a.2.5 §5.8: the four settings operations convert at this one boundary. */
describe('helper contract for model and reasoning settings', () => {
  const CLIENT_REQUEST_ID: string = '5d1f0c2e-8a7b-4e3d-9c1a-2b3c4d5e6f72'

  it('omits the keys the user did not set', () => {
    const modelOnly = encodeHelperRequest({
      requestId: REQUEST_ID,
      operation: 'request_session_settings',
      payload: { sessionId: SESSION_ID, clientRequestId: CLIENT_REQUEST_ID, modelName: 'gpt-5.5' }
    })
    const levelOnly = encodeHelperRequest({
      requestId: REQUEST_ID,
      operation: 'request_session_settings',
      payload: { sessionId: SESSION_ID, clientRequestId: CLIENT_REQUEST_ID, reasoningLevel: 'high' }
    })

    expect(modelOnly.payload).toEqual({ session_id: SESSION_ID, client_request_id: CLIENT_REQUEST_ID, model_name: 'gpt-5.5' })
    expect(levelOnly.payload).toEqual({ session_id: SESSION_ID, client_request_id: CLIENT_REQUEST_ID, reasoning_level: 'high' })
  })

  it('encodes the session id and the request id of the read operations', () => {
    expect(
      encodeHelperRequest({ requestId: REQUEST_ID, operation: 'get_session_settings', payload: { sessionId: SESSION_ID } }).payload
    ).toEqual({ session_id: SESSION_ID })
    expect(
      encodeHelperRequest({ requestId: REQUEST_ID, operation: 'get_settings_receipt', payload: { clientRequestId: CLIENT_REQUEST_ID } })
        .payload
    ).toEqual({ client_request_id: CLIENT_REQUEST_ID })
    expect(encodeHelperRequest({ requestId: REQUEST_ID, operation: 'list_models', payload: {} }).payload).toEqual({})
  })

  it('decodes a settings receipt, a settings view and a model list into camelCase', () => {
    expect(
      decodeHelperResult({
        operation: 'get_settings_receipt',
        payload: { client_request_id: CLIENT_REQUEST_ID, session_id: SESSION_ID, state: 'applied', outcome_message: null }
      })
    ).toEqual({ clientRequestId: CLIENT_REQUEST_ID, sessionId: SESSION_ID, state: 'applied', outcomeMessage: null })
    expect(
      decodeHelperResult({
        operation: 'get_session_settings',
        payload: { model_name: null, reasoning_level: null, source: 'saved', can_change: false }
      })
    ).toEqual({ modelName: null, reasoningLevel: null, source: 'saved', canChange: false })
    expect(decodeHelperResult({ operation: 'list_models', payload: { models: [] } })).toEqual([])
  })

  it('rejects a receipt whose state breaks the contract', () => {
    expect(() =>
      decodeHelperResult({
        operation: 'get_settings_receipt',
        payload: { client_request_id: CLIENT_REQUEST_ID, session_id: SESSION_ID, state: 'done', outcome_message: null }
      })
    ).toThrow()
  })
})

/** 113.a.2.6 §6.2: slash_command events carry snake_case result fields that convert at this boundary. */
describe('helper contract for slash_command history events', () => {
  const wireEvent = {
    event_id: 'event-1',
    sequence: 1,
    turn_id: 'turn-1',
    iteration: 0,
    kind: 'slash_command',
    recorded_at: '2026-11-28T10:00:00Z',
    text: '/queue edit 1',
    delta_kind: null,
    block_id: null,
    tool_name: null,
    tool_call_id: null,
    tool_input_preview: null,
    tool_output: null,
    error_message: null,
    channel_message_id: 'msg-1'
  }

  function decodeEvent(extra: Record<string, unknown>) {
    return decodeHelperResult({
      operation: 'read_session_history',
      payload: {
        session_id: SESSION_ID,
        events: [{ ...wireEvent, ...extra }],
        last_sequence: 1,
        revision: 'rev-1',
        earlier_omitted: false
      }
    }) as { events: Array<Record<string, unknown>> }
  }

  it('decodes result text, status and restore draft into camelCase', () => {
    const [event] = decodeEvent({ result_text: 'Editing', command_status: 'completed', restore_draft: 'hello' }).events
    expect(event).toMatchObject({ kind: 'slash_command', resultText: 'Editing', commandStatus: 'completed', restoreDraft: 'hello' })
  })

  it('treats absent result fields as null, as an older helper sends them', () => {
    const [event] = decodeEvent({}).events
    expect(event).toMatchObject({ resultText: null, commandStatus: null, restoreDraft: null })
  })

  it('rejects an unknown command status', () => {
    expect(() => decodeEvent({ result_text: 'x', command_status: 'weird' })).toThrow()
  })
})

/** 113.a.2.7: new history kinds, settings fields and session topic fields convert at this boundary. */
describe('helper contract for command progress, settings lines and topics (113.a.2.7)', () => {
  const wireEvent = {
    event_id: 'event-9',
    sequence: 9,
    turn_id: 'turn-9',
    iteration: 0,
    kind: 'session_settings_changed',
    recorded_at: '2026-11-28T10:00:00Z',
    text: null,
    delta_kind: null,
    block_id: null,
    tool_name: null,
    tool_call_id: null,
    tool_input_preview: null,
    tool_output: null,
    error_message: null,
    channel_message_id: null
  }

  function decodeEvent(extra: Record<string, unknown>) {
    return decodeHelperResult({
      operation: 'read_session_history',
      payload: { session_id: SESSION_ID, events: [{ ...wireEvent, ...extra }], last_sequence: 9, revision: 'rev-1', earlier_omitted: false }
    }) as { events: Array<Record<string, unknown>> }
  }

  it('decodes the snake_case settings fields into camelCase', () => {
    const [event] = decodeEvent({
      previous_model_name: 'gpt-5.6-terra',
      previous_reasoning_level: 'medium',
      model_name: 'gpt-6-luna',
      reasoning_level: 'xhigh'
    }).events

    expect(event).toMatchObject({
      kind: 'session_settings_changed',
      previousModelName: 'gpt-5.6-terra',
      previousReasoningLevel: 'medium',
      modelName: 'gpt-6-luna',
      reasoningLevel: 'xhigh'
    })
  })

  it('decodes the slash_command_started kind', () => {
    const [event] = decodeEvent({ kind: 'slash_command_started', text: '/compact', channel_message_id: 'msg-1' }).events

    expect(event).toMatchObject({ kind: 'slash_command_started', text: '/compact', channelMessageId: 'msg-1' })
  })

  it('decodes a tool file change into camelCase pairs (114 §4.5)', () => {
    const [event] = decodeEvent({
      kind: 'tool_call',
      tool_name: 'edit',
      tool_file_change: { operation: 'edit', path: 'src/a.ts', edits: [{ old_text: 'one', new_text: 'two', extra: 1 }], content: null }
    }).events

    expect(event.toolFileChange).toEqual({ operation: 'edit', path: 'src/a.ts', edits: [{ oldText: 'one', newText: 'two' }] })
  })

  it('decodes a write change with its content', () => {
    const [event] = decodeEvent({ tool_file_change: { operation: 'write', path: 'new.txt', edits: [], content: 'hello\n' } }).events

    expect(event.toolFileChange).toEqual({ operation: 'write', path: 'new.txt', content: 'hello\n' })
  })

  it('decodes an absent tool file change to null, as an older helper sends it', () => {
    const [event] = decodeEvent({}).events

    expect(event.toolFileChange).toBeNull()
  })

  it('WHEN a newer helper sends a change shape this desktop does not know THEN that change is null and the page is intact', () => {
    const page = decodeHelperResult({
      operation: 'read_session_history',
      payload: {
        session_id: SESSION_ID,
        events: [
          { ...wireEvent, tool_file_change: { operation: 'rename', path: 'a', to: 'b' } },
          { ...wireEvent, sequence: 2, event_id: 'event-2', tool_file_change: { operation: 'write', path: 'b', edits: [], content: 'x' } }
        ],
        last_sequence: 9,
        revision: 'rev-1',
        earlier_omitted: false
      }
    }) as { events: Array<Record<string, unknown>> }

    expect(page.events.map((event: Record<string, unknown>): unknown => event.toolFileChange)).toEqual([
      null,
      { operation: 'write', path: 'b', content: 'x' }
    ])
  })

  it('decodes absent settings fields to null, as an older helper sends them', () => {
    const [event] = decodeEvent({}).events

    expect(event).toMatchObject({ previousModelName: null, previousReasoningLevel: null, modelName: null, reasoningLevel: null })
  })

  const wireSession = {
    session_id: SESSION_ID,
    label: 'Desktop table rendering fix',
    project_path: '/work/slo',
    project_name: 'slo',
    updated_at: '2026-11-28T10:00:00Z',
    availability: 'live',
    activity: 'idle'
  }

  it('decodes topic_name and short_id into topicName and shortId', () => {
    const [session] = decodeHelperResult({
      operation: 'list_sessions',
      payload: { sessions: [{ ...wireSession, topic_name: 'Desktop table rendering fix', short_id: SESSION_ID.slice(0, 8) }] }
    }) as Array<Record<string, unknown>>

    expect(session).toMatchObject({ topicName: 'Desktop table rendering fix', shortId: SESSION_ID.slice(0, 8) })
  })

  it('decodes an older helper session to a null topic and the first 8 characters as the short id', () => {
    const [session] = decodeHelperResult({
      operation: 'list_sessions',
      payload: { sessions: [wireSession] }
    }) as Array<Record<string, unknown>>

    expect(session).toMatchObject({ topicName: null, shortId: SESSION_ID.slice(0, 8) })
  })

  const PARENT_SESSION_ID: string = '3c2b1a00-9d8e-4f7a-8b6c-5d4e3f2a1b0c'

  it('decodes parent_session_id and session_role into parentSessionId and sessionRole (113.a.2.12 §3)', () => {
    const [session] = decodeHelperResult({
      operation: 'list_sessions',
      payload: { sessions: [{ ...wireSession, parent_session_id: PARENT_SESSION_ID, session_role: 'sub_agent' }] }
    }) as Array<Record<string, unknown>>

    expect(session).toMatchObject({ parentSessionId: PARENT_SESSION_ID, sessionRole: 'sub_agent' })
  })

  it('decodes an older helper session to no parent and a primary role (113.a.2.12 §3)', () => {
    const [session] = decodeHelperResult({
      operation: 'list_sessions',
      payload: { sessions: [wireSession] }
    }) as Array<Record<string, unknown>>

    expect(session).toMatchObject({ parentSessionId: null, sessionRole: 'primary' })
  })

  it('reads an unknown session_role as primary and keeps the rest of the list (113.a.2.12 §3)', () => {
    const sessions = decodeHelperResult({
      operation: 'list_sessions',
      payload: {
        sessions: [
          { ...wireSession, parent_session_id: PARENT_SESSION_ID, session_role: 'leader' },
          { ...wireSession, session_id: PARENT_SESSION_ID, session_role: 'headless' }
        ]
      }
    }) as Array<Record<string, unknown>>

    expect(sessions).toHaveLength(2)
    expect(sessions[0]).toMatchObject({ sessionId: SESSION_ID, parentSessionId: PARENT_SESSION_ID, sessionRole: 'primary' })
    expect(sessions[1]).toMatchObject({ sessionId: PARENT_SESSION_ID, sessionRole: 'headless' })
  })

  it.each([['a value that is not a UUID', 'not-a-uuid'], ['a number', 42]])(
    'reads a parent_session_id that is %s as no parent and keeps the role (113.a.2.12 §3)',
    (_description: string, parentSessionId: unknown) => {
      const [session] = decodeHelperResult({
        operation: 'list_sessions',
        payload: { sessions: [{ ...wireSession, parent_session_id: parentSessionId, session_role: 'sub_agent' }] }
      }) as Array<Record<string, unknown>>

      expect(session).toMatchObject({ sessionId: SESSION_ID, parentSessionId: null, sessionRole: 'sub_agent' })
    }
  )

  it('still refuses a list whose session breaks a strict field (113.a.2.12 §3)', () => {
    expect(() =>
      decodeHelperResult({
        operation: 'list_sessions',
        payload: { sessions: [{ ...wireSession, availability: 'paused', session_role: 'leader' }] }
      })
    ).toThrow()
  })

  it('logs each unreadable field once, by name and without its value (113.a.2.12 §3)', async () => {
    vi.resetModules()
    const warn = vi.spyOn(console, 'warn').mockImplementation((): void => undefined)
    const freshContract = await import('../src/main/helper/helperContract')
    const unreadableList = {
      sessions: [
        { ...wireSession, parent_session_id: 'not-a-uuid', session_role: 'leader' },
        { ...wireSession, session_id: PARENT_SESSION_ID, parent_session_id: 'also-bad', session_role: 'chief' }
      ]
    }

    freshContract.decodeHelperResult({ operation: 'list_sessions', payload: unreadableList })
    freshContract.decodeHelperResult({ operation: 'list_sessions', payload: unreadableList })

    const messages: string[] = warn.mock.calls.map((call: unknown[]): string => String(call[0]))
    warn.mockRestore()
    expect(messages).toHaveLength(2)
    expect(messages.filter((message: string): boolean => message.includes('parent_session_id'))).toHaveLength(1)
    expect(messages.filter((message: string): boolean => message.includes('session_role'))).toHaveLength(1)
    expect(messages.join(' ')).not.toMatch(/not-a-uuid|also-bad|leader|chief/)
  })
})

/** 113.a.2.8 §9.6: sign-in operations convert at this boundary; an OAuth start never writes an api_key key. */
describe('helper contract for provider sign-in (113.a.2.8)', () => {
  const ATTEMPT_ID: string = '0b6f3a2e-7c1d-4e5f-8a9b-1c2d3e4f5a6b'

  it('writes the api key with the snake_case attempt fields for an api key start', () => {
    const frame = encodeHelperRequest({
      requestId: REQUEST_ID,
      operation: 'start_provider_sign_in',
      payload: { attemptId: ATTEMPT_ID, provider: 'kimi_for_coding', method: 'api_key', apiKey: 'sk-test-key' }
    })

    expect(frame.payload).toEqual({ attempt_id: ATTEMPT_ID, provider: 'kimi_for_coding', method: 'api_key', api_key: 'sk-test-key' })
  })

  it('writes no api_key key at all for a browser start', () => {
    const frame = encodeHelperRequest({
      requestId: REQUEST_ID,
      operation: 'start_provider_sign_in',
      payload: { attemptId: ATTEMPT_ID, provider: 'anthropic', method: 'browser_authorization' }
    })

    expect(frame.payload).toEqual({ attempt_id: ATTEMPT_ID, provider: 'anthropic', method: 'browser_authorization' })
    expect(frame.payload).not.toHaveProperty('api_key')
  })

  it('writes the attempt id and the pasted response for a submit', () => {
    const frame = encodeHelperRequest({
      requestId: REQUEST_ID,
      operation: 'submit_authorization_response',
      payload: { attemptId: ATTEMPT_ID, authorizationResponse: 'code#state' }
    })

    expect(frame.payload).toEqual({ attempt_id: ATTEMPT_ID, authorization_response: 'code#state' })
  })

  it('writes only the attempt id for a cancel', () => {
    const frame = encodeHelperRequest({
      requestId: REQUEST_ID,
      operation: 'cancel_provider_sign_in',
      payload: { attemptId: ATTEMPT_ID }
    })

    expect(frame.payload).toEqual({ attempt_id: ATTEMPT_ID })
  })

  it('decodes a provider list into camelCase and keeps a null expiry as null', () => {
    const providers = decodeHelperResult({
      operation: 'list_provider_authentications',
      payload: {
        providers: [
          {
            provider: 'anthropic',
            display_name: 'Anthropic (Claude / Claude Code)',
            methods: ['browser_authorization', 'api_key'],
            state: 'signed_in',
            source: 'store',
            auth_type: 'oauth',
            subject: 'signed-in-user',
            expires_at: null,
            notice: null
          },
          {
            provider: 'openrouter',
            display_name: 'OpenRouter',
            methods: ['api_key'],
            state: 'signed_out',
            source: null,
            auth_type: null,
            subject: null,
            expires_at: null,
            notice: null
          }
        ]
      }
    })

    expect(providers).toEqual([
      {
        provider: 'anthropic',
        displayName: 'Anthropic (Claude / Claude Code)',
        methods: ['browser_authorization', 'api_key'],
        state: 'signed_in',
        source: 'store',
        authType: 'oauth',
        subject: 'signed-in-user',
        expiresAt: null,
        notice: null
      },
      {
        provider: 'openrouter',
        displayName: 'OpenRouter',
        methods: ['api_key'],
        state: 'signed_out',
        source: null,
        authType: null,
        subject: null,
        expiresAt: null,
        notice: null
      }
    ])
  })

  it('decodes a start, a submit and a cancel to null when the helper answers with an empty object', () => {
    for (const operation of ['start_provider_sign_in', 'submit_authorization_response', 'cancel_provider_sign_in'] as const) {
      expect(decodeHelperResult({ operation, payload: {} })).toBeNull()
    }
  })
})

/** 113.a.2.8 §9.6: authentication event frames convert to a main-only page URL plus a renderer-safe update. */
describe('parseHelperFrame for sign-in events (113.a.2.8)', () => {
  const ATTEMPT_ID: string = '0b6f3a2e-7c1d-4e5f-8a9b-1c2d3e4f5a6b'
  const SUBSCRIPTION_ID: string = '9b8a7f6e-5d4c-4b3a-8291-0f1e2d3c4b5a'
  const AUTHORIZATION_PAGE_URL: string = 'https://auth.example.test/authorize?state=test-state'

  function authenticationFrame(payload: Record<string, unknown>): Record<string, unknown> {
    return {
      protocol_version: 1,
      subscription_id: ATTEMPT_ID,
      event: 'authentication_update',
      payload: { attempt_id: ATTEMPT_ID, ...payload }
    }
  }

  it('keeps the browser authorize URL out of the update and reports that a page is held', () => {
    const frame = parseHelperFrame(
      authenticationFrame({
        provider: 'anthropic',
        method: 'browser_authorization',
        stage: 'browser_authorization',
        authorization_page_url: AUTHORIZATION_PAGE_URL,
        redirect_uri: 'http://127.0.0.1:53692/callback',
        user_code: null,
        verification_uri: null,
        expires_in_seconds: null,
        subject: null,
        message: null,
        failure_code: null
      })
    )

    // toStrictEqual, not toEqual: an update that carried `authorizationPageUrl: undefined` must still fail.
    expect(frame).toStrictEqual({
      kind: 'event',
      event: {
        kind: 'authentication',
        update: {
          attemptId: ATTEMPT_ID,
          provider: 'anthropic',
          method: 'browser_authorization',
          stage: 'browser_authorization',
          hasAuthorizationPage: true,
          redirectUri: 'http://127.0.0.1:53692/callback',
          userCode: null,
          verificationUri: null,
          expiresInSeconds: null,
          subject: null,
          message: null,
          failureCode: null
        },
        authorizationPageUrl: AUTHORIZATION_PAGE_URL
      }
    })
  })

  it('reports no page and a null page URL when the update carries no authorization page, with omitted fields as null', () => {
    const frame = parseHelperFrame(authenticationFrame({ provider: 'openai', method: 'api_key', stage: 'succeeded', message: 'API key saved.' }))

    expect(frame).toEqual({
      kind: 'event',
      event: {
        kind: 'authentication',
        update: {
          attemptId: ATTEMPT_ID,
          provider: 'openai',
          method: 'api_key',
          stage: 'succeeded',
          hasAuthorizationPage: false,
          redirectUri: null,
          userCode: null,
          verificationUri: null,
          expiresInSeconds: null,
          subject: null,
          message: 'API key saved.',
          failureCode: null
        },
        authorizationPageUrl: null
      }
    })
  })

  it('converts a history event to a history notice with the subscription id', () => {
    const frame = parseHelperFrame({
      protocol_version: 1,
      subscription_id: SUBSCRIPTION_ID,
      event: 'history_events',
      payload: { kind: 'history_events', page: null, error: null }
    })

    expect(frame).toEqual({
      kind: 'event',
      event: {
        kind: 'history',
        notice: { subscriptionId: SUBSCRIPTION_ID, update: { kind: 'history_events', page: null, error: null } }
      }
    })
  })

  it('returns null when the subscription id differs from the attempt id in the payload', () => {
    const frame = parseHelperFrame({ ...authenticationFrame({ provider: 'openai', method: 'api_key', stage: 'verifying' }), subscription_id: SUBSCRIPTION_ID })

    expect(frame).toBeNull()
  })

  it('returns null when the update stage is not a sign-in stage', () => {
    const frame = parseHelperFrame(authenticationFrame({ provider: 'openai', method: 'api_key', stage: 'half_done' }))

    expect(frame).toBeNull()
  })
})

/** 114.a.4 §6.3.4: the four read-side workspace operations convert at this one boundary. */
describe('helper contract for the workspace read operations (114.a.4)', () => {
  const VERSION_WIRE = { mtime_ns: '1764840000123456789', size_bytes: 19, sha256: 'b'.repeat(64) }

  it('encodes each payload with exactly the helper keys', () => {
    const encode = (frame: { readonly payload: Record<string, unknown> }): Record<string, unknown> => frame.payload

    expect(encode(encodeHelperRequest({ requestId: REQUEST_ID, operation: 'workspace_stat', payload: { sessionId: SESSION_ID, paths: ['a.ts'] } }))).toEqual({
      session_id: SESSION_ID,
      paths: ['a.ts']
    })
    expect(encode(encodeHelperRequest({ requestId: REQUEST_ID, operation: 'workspace_list', payload: { sessionId: SESSION_ID, directory: 'src' } }))).toEqual({
      session_id: SESSION_ID,
      directory: 'src'
    })
    expect(encode(encodeHelperRequest({ requestId: REQUEST_ID, operation: 'workspace_list_files', payload: { sessionId: SESSION_ID } }))).toEqual({
      session_id: SESSION_ID
    })
    expect(
      encode(
        encodeHelperRequest({
          requestId: REQUEST_ID,
          operation: 'workspace_read',
          payload: { sessionId: SESSION_ID, path: 'a.ts', offsetBytes: 786_432, maxBytes: 786_432 }
        })
      )
    ).toEqual({ session_id: SESSION_ID, path: 'a.ts', offset_bytes: 786_432, max_bytes: 786_432 })
  })

  it('decodes a read chunk into camelCase with the nanosecond time kept as text', () => {
    const chunk = decodeHelperResult({
      operation: 'workspace_read',
      payload: {
        path: 'src/app.ts',
        version: VERSION_WIRE,
        total_bytes: 19,
        offset_bytes: 0,
        chunk_base64: 'ZXhwb3J0IGNvbnN0IGEgPSAxCg==',
        is_last: true,
        is_binary: false,
        read_only_reason: null,
        line_ending: 'lf'
      }
    })

    expect(chunk).toEqual({
      path: 'src/app.ts',
      version: { mtimeNs: '1764840000123456789', sizeBytes: 19, sha256: 'b'.repeat(64) },
      totalBytes: 19,
      offsetBytes: 0,
      chunkBase64: 'ZXhwb3J0IGNvbnN0IGEgPSAxCg==',
      isLast: true,
      isBinary: false,
      readOnlyReason: null,
      lineEnding: 'lf'
    })
  })

  it('decodes a listing, an index and a stat batch whose items may fail', () => {
    const listing = decodeHelperResult({
      operation: 'workspace_list',
      payload: {
        directory: '',
        entries: [{ name: 'src', path: 'src', kind: 'directory', size_bytes: null, is_symlink: false }],
        truncated: false
      }
    })
    const index = decodeHelperResult({ operation: 'workspace_list_files', payload: { paths: ['a.ts'], truncated: true } })
    const stat = decodeHelperResult({
      operation: 'workspace_stat',
      payload: {
        items: [
          {
            path: 'a.ts',
            outcome: 'ok',
            entry: { name: 'a.ts', path: 'a.ts', kind: 'file', size_bytes: 3, is_symlink: false },
            stamp: { mtime_ns: '17', size_bytes: 3 },
            error: null
          },
          { path: '../x', outcome: 'error', error: { code: 'path_outside_worktree', message: 'Outside.' } }
        ]
      }
    })

    expect(listing).toEqual({
      directory: '',
      entries: [{ name: 'src', path: 'src', kind: 'directory', sizeBytes: null, isSymlink: false }],
      truncated: false
    })
    expect(index).toEqual({ paths: ['a.ts'], truncated: true })
    expect(stat).toEqual([
      {
        path: 'a.ts',
        outcome: 'ok',
        entry: { name: 'a.ts', path: 'a.ts', kind: 'file', sizeBytes: 3, isSymlink: false },
        stamp: { mtimeNs: '17', sizeBytes: 3 },
        error: null
      },
      { path: '../x', outcome: 'error', entry: null, stamp: null, error: { code: 'path_outside_worktree', message: 'Outside.' } }
    ])
  })

  it('rejects an entry of unknown kind', () => {
    expect(() =>
      decodeHelperResult({
        operation: 'workspace_list',
        payload: { directory: '', entries: [{ name: 'x', path: 'x', kind: 'socket', size_bytes: null, is_symlink: false }], truncated: false }
      })
    ).toThrow()
  })
})

/** 114.a.5 §6.3.4: the write operation converts at the same boundary. */
describe('helper contract for workspace_write (114.a.5)', () => {
  const VERSION = { mtimeNs: '1764840000123456789', sizeBytes: 3, sha256: 'c'.repeat(64) }

  it('encodes the replaced version in snake_case and leaves it out for must_not_exist', () => {
    const replacing = encodeHelperRequest({
      requestId: REQUEST_ID,
      operation: 'workspace_write',
      payload: { sessionId: SESSION_ID, path: 'a.ts', contentBase64: 'eAo=', precondition: 'version_matches', expectedVersion: VERSION }
    })
    const creating = encodeHelperRequest({
      requestId: REQUEST_ID,
      operation: 'workspace_write',
      payload: { sessionId: SESSION_ID, path: 'b.ts', contentBase64: 'eAo=', precondition: 'must_not_exist' }
    })

    expect(replacing.payload).toEqual({
      session_id: SESSION_ID,
      path: 'a.ts',
      content_base64: 'eAo=',
      precondition: 'version_matches',
      expected_version: { mtime_ns: '1764840000123456789', size_bytes: 3, sha256: 'c'.repeat(64) }
    })
    expect(creating.payload).toEqual({ session_id: SESSION_ID, path: 'b.ts', content_base64: 'eAo=', precondition: 'must_not_exist' })
  })

  it('decodes the written path and its new version', () => {
    const written = decodeHelperResult({
      operation: 'workspace_write',
      payload: { path: 'src/a.ts', version: { mtime_ns: '1764840000123456789', size_bytes: 3, sha256: 'c'.repeat(64) } }
    })

    expect(written).toEqual({ path: 'src/a.ts', version: VERSION })
  })
})

/** 114.a.6 §6.3.4: the HEAD text operation converts at the same boundary. */
describe('helper contract for workspace_head_text (114.a.6)', () => {
  it('encodes the session and path in snake_case', () => {
    const request = encodeHelperRequest({ requestId: REQUEST_ID, operation: 'workspace_head_text', payload: { sessionId: SESSION_ID, path: 'src/a.ts' } })

    expect(request.payload).toEqual({ session_id: SESSION_ID, path: 'src/a.ts' })
  })

  it('decodes the HEAD content and the reasons there is none', () => {
    const found = decodeHelperResult({
      operation: 'workspace_head_text',
      payload: { path: 'src/a.ts', exists_in_head: true, content_base64: 'eAo=', is_binary: false, reason: null }
    })
    const noRepository = decodeHelperResult({
      operation: 'workspace_head_text',
      payload: { path: 'a.ts', exists_in_head: false, content_base64: null, is_binary: false, reason: 'not_a_repository' }
    })

    expect(found).toEqual({ path: 'src/a.ts', existsInHead: true, contentBase64: 'eAo=', isBinary: false, reason: null })
    expect(noRepository).toEqual({ path: 'a.ts', existsInHead: false, contentBase64: null, isBinary: false, reason: 'not_a_repository' })
  })
})

/** 114.b.P §4.2: the slash-command list converts at the same boundary. */
describe('helper contract for list_slash_commands (114.b.P)', () => {
  const wireTree = {
    name: 'tree',
    description: 'show session history as a tree',
    aliases: [],
    argument_mode: 'enumerated',
    usage: '/tree [textual|markdown|html]',
    argument_hint: 'format',
    argument_choices: ['textual', 'markdown', 'html']
  }

  it('sends an empty payload', () => {
    expect(encodeHelperRequest({ requestId: REQUEST_ID, operation: 'list_slash_commands', payload: {} }).payload).toEqual({})
  })

  it('decodes each command into camelCase in the helper order', () => {
    const commands = decodeHelperResult({
      operation: 'list_slash_commands',
      payload: { commands: [wireTree, { ...wireTree, name: 'exit', aliases: ['quit', 'q'], argument_mode: 'none', usage: null, argument_hint: null, argument_choices: [] }] }
    })

    expect(commands).toEqual([
      {
        name: 'tree',
        description: 'show session history as a tree',
        aliases: [],
        argumentMode: 'enumerated',
        usage: '/tree [textual|markdown|html]',
        argumentHint: 'format',
        argumentChoices: ['textual', 'markdown', 'html']
      },
      {
        name: 'exit',
        description: 'show session history as a tree',
        aliases: ['quit', 'q'],
        argumentMode: 'none',
        usage: null,
        argumentHint: null,
        argumentChoices: []
      }
    ])
  })

  it('rejects a command whose argument mode breaks the contract', () => {
    expect(() => decodeHelperResult({ operation: 'list_slash_commands', payload: { commands: [{ ...wireTree, argument_mode: 'menu' }] } })).toThrow()
  })
})

/** 114.b.E: the working-tree status converts at the same boundary. */
describe('helper contract for workspace_git_status (114.b.E)', () => {
  it('encodes the session in snake_case', () => {
    const request = encodeHelperRequest({ requestId: REQUEST_ID, operation: 'workspace_git_status', payload: { sessionId: SESSION_ID } })

    expect(request.payload).toEqual({ session_id: SESSION_ID })
  })

  it('decodes the branch and the changed files, and refuses an unknown change kind', () => {
    const status = decodeHelperResult({
      operation: 'workspace_git_status',
      payload: { is_repository: true, branch: 'feat/x', changes: [{ path: 'src/a.ts', change: 'modified' }], truncated: false }
    })

    expect(status).toEqual({ isRepository: true, branch: 'feat/x', changes: [{ path: 'src/a.ts', change: 'modified' }], truncated: false })
    expect(() =>
      decodeHelperResult({
        operation: 'workspace_git_status',
        payload: { is_repository: true, branch: null, changes: [{ path: 'a', change: 'renamed' }], truncated: false }
      })
    ).toThrow()
  })
})

