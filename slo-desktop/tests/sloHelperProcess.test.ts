import { fileURLToPath } from 'node:url'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { DesktopBridgeError } from '../src/shared/contract'
import { SloHelperProcess, type HelperCommand } from '../src/main/helper/sloHelperProcess'
import type { HelperEventFrame } from '../src/main/helper/helperContract'

const FAKE_HELPER_PATH = fileURLToPath(new URL('./fixtures/fake-helper.mjs', import.meta.url))
const SESSION_ID = '6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f'
const SUBSCRIPTION_ID = '9b8a7f6e-5d4c-4b3a-8291-0f1e2d3c4b5a'

type FakeScenario = 'answer' | 'reject-with-error' | 'silent' | 'exit-mid-request' | 'ignore-stdin-close'

interface RecordedExit {
  readonly code: number | null
}

interface FakeHelperRun {
  readonly helper: SloHelperProcess
  readonly events: HelperEventFrame[]
  readonly exits: RecordedExit[]
}

const startedHelpers: SloHelperProcess[] = []

function startFakeHelper(input: { readonly scenario: FakeScenario }): FakeHelperRun {
  const events: HelperEventFrame[] = []
  const exits: RecordedExit[] = []
  const command: HelperCommand = { executable: process.execPath, args: [FAKE_HELPER_PATH, input.scenario] }
  const helper = new SloHelperProcess({
    command,
    onEvent: (frame) => {
      events.push(frame)
    },
    onExit: (exit) => {
      exits.push(exit)
    }
  })
  helper.start()
  startedHelpers.push(helper)
  return { helper, events, exits }
}

/** Resolves to the rejection reason, so a test can assert on the error object itself. */
function captureRejection(promise: Promise<unknown>): Promise<unknown> {
  return promise.then(
    () => {
      throw new Error('expected the promise to reject')
    },
    (reason: unknown) => reason
  )
}

afterEach(async () => {
  vi.useRealTimers()
  await Promise.all(startedHelpers.splice(0).map((helper) => helper.stop()))
})

describe('SloHelperProcess', () => {
  it('returns a camelCase history page when the helper answers read_session_history', async () => {
    const { helper } = startFakeHelper({ scenario: 'answer' })

    const page = await helper.request({
      operation: 'read_session_history',
      payload: { sessionId: SESSION_ID, afterSequence: 3 }
    })

    expect(page).toEqual({
      sessionId: SESSION_ID,
      lastSequence: 4,
      revision: 'rev-1',
      earlierOmitted: false,
      events: [
        {
          eventId: 'evt-4',
          sequence: 4,
          turnId: 'turn-1',
          iteration: 0,
          kind: 'assistant_delta',
          recordedAt: '2026-11-28T09:00:00Z',
          text: 'café',
          deltaKind: 'answer',
          blockId: 'block-1',
          toolName: null,
          toolCallId: null,
          toolInputPreview: null,
          toolOutput: null,
          errorMessage: null,
          channelMessageId: null,
          resultText: null,
          commandStatus: null,
          restoreDraft: null,
          previousModelName: null,
          previousReasoningLevel: null,
          modelName: null,
          reasoningLevel: null,
          // The fake helper predates 114.a.2, so it sends no tool file change.
          toolFileChange: null
        }
      ]
    })
  })

  it('returns live summaries with ownerKind null when the helper omits owner_kind', async () => {
    const { helper } = startFakeHelper({ scenario: 'answer' })

    const sessions = await helper.request({ operation: 'list_sessions', payload: {} })

    expect(sessions).toEqual([
      {
        sessionId: SESSION_ID,
        label: 'Refactor parser',
        topicName: null,
        shortId: SESSION_ID.slice(0, 8),
        projectPath: '/Users/dev/app',
        projectName: 'app',
        updatedAt: '2026-11-28T09:00:00Z',
        availability: 'live',
        activity: 'working',
        ownerKind: null,
        parentSessionId: null,
        sessionRole: 'primary'
      }
    ])
  })

  it('rejects with a DesktopBridgeError carrying the helper error code when the helper answers with an error', async () => {
    const { helper } = startFakeHelper({ scenario: 'reject-with-error' })

    const reason = await captureRejection(
      helper.request({ operation: 'read_session_history', payload: { sessionId: SESSION_ID, afterSequence: 0 } })
    )

    expect(reason).toBeInstanceOf(DesktopBridgeError)
    expect(reason).toMatchObject({ code: 'session_not_found', message: 'Session was not found.' })
  })

  it('passes a camelCase follow update to onEvent when the helper emits an event frame', async () => {
    const { helper, events } = startFakeHelper({ scenario: 'answer' })

    const started = await helper.request({
      operation: 'follow_session_history',
      payload: { sessionId: SESSION_ID, afterSequence: 3 }
    })

    expect(started).toEqual({ subscriptionId: SUBSCRIPTION_ID })
    await vi.waitFor(() => expect(events).toHaveLength(1))
    expect(events[0]).toMatchObject({
      kind: 'history',
      notice: {
        subscriptionId: SUBSCRIPTION_ID,
        update: { kind: 'history_events', error: null, page: { sessionId: SESSION_ID, lastSequence: 4 } }
      }
    })
  })

  it('rejects a pending request with helper_unavailable and reports the exit when the helper exits mid-request', async () => {
    const { helper, exits } = startFakeHelper({ scenario: 'exit-mid-request' })

    const reason = await captureRejection(helper.request({ operation: 'list_sessions', payload: {} }))

    expect(reason).toBeInstanceOf(DesktopBridgeError)
    expect(reason).toMatchObject({ code: 'helper_unavailable' })
    await vi.waitFor(() => expect(exits).toEqual([{ code: 3, spawnErrorCode: null }]))
  })

  it('rejects with helper_unavailable when a request is sent after the helper exited', async () => {
    const { helper, exits } = startFakeHelper({ scenario: 'exit-mid-request' })
    await captureRejection(helper.request({ operation: 'list_sessions', payload: {} }))
    await vi.waitFor(() => expect(exits).toHaveLength(1))

    const reason = await captureRejection(helper.request({ operation: 'list_sessions', payload: {} }))

    expect(reason).toMatchObject({ code: 'helper_unavailable' })
  })

  it('rejects with helper_timeout when the helper does not answer within 10 seconds', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const { helper } = startFakeHelper({ scenario: 'silent' })
    const pendingRequest = captureRejection(helper.request({ operation: 'list_sessions', payload: {} }))

    await vi.advanceTimersByTimeAsync(10_000)

    expect(await pendingRequest).toMatchObject({ code: 'helper_timeout' })
  })

  it('exits with code 0 without SIGTERM when stop closes stdin and the helper exits on its own', async () => {
    const { helper, exits } = startFakeHelper({ scenario: 'answer' })
    await helper.request({ operation: 'list_sessions', payload: {} })

    await helper.stop()

    expect(exits).toEqual([{ code: 0, spawnErrorCode: null }])
  })

  it('sends SIGTERM after the 2 second grace when the helper ignores the end of stdin', async () => {
    const { helper, exits } = startFakeHelper({ scenario: 'ignore-stdin-close' })
    const stopStartedAt = Date.now()

    await helper.stop()

    expect(Date.now() - stopStartedAt).toBeGreaterThanOrEqual(1_500)
    expect(exits).toEqual([{ code: null, spawnErrorCode: null }])
  })

  it('reports helper_unavailable and a null exit code when the executable cannot start', async () => {
    const exits: RecordedExit[] = []
    const helper = new SloHelperProcess({
      command: { executable: '/nonexistent/slo-helper-binary', args: [] },
      onEvent: () => undefined,
      onExit: (exit) => {
        exits.push(exit)
      }
    })
    helper.start()

    const reason = await captureRejection(helper.request({ operation: 'list_sessions', payload: {} }))

    expect(reason).toMatchObject({ code: 'helper_unavailable' })
    expect(exits).toEqual([{ code: null, spawnErrorCode: 'ENOENT' }])
  })

  it('keeps the running helper when start is called again while it runs', async () => {
    const { helper, exits } = startFakeHelper({ scenario: 'answer' })

    helper.start()
    const sessions = await helper.request({ operation: 'list_sessions', payload: {} })

    expect(sessions).toHaveLength(1)
    expect(exits).toEqual([])
  })
})

describe('SloHelperProcess model and reasoning operations (113.a.2.5 §5.8)', () => {
  const REQUEST_ID = '5d1f0c2e-8a7b-4e3d-9c1a-2b3c4d5e6f70'

  it('returns camelCase model options for list_models', async () => {
    const { helper } = startFakeHelper({ scenario: 'answer' })

    const models = await helper.request({ operation: 'list_models', payload: {} })

    expect(models).toEqual([
      {
        modelName: 'claude-opus-5-5',
        displayName: 'Claude Opus 5.5',
        provider: 'anthropic',
        reasoningLevels: ['low', 'high'],
        defaultReasoningLevel: 'high'
      }
    ])
  })

  it('returns camelCase settings for get_session_settings', async () => {
    const { helper } = startFakeHelper({ scenario: 'answer' })

    const settings = await helper.request({ operation: 'get_session_settings', payload: { sessionId: SESSION_ID } })

    expect(settings).toEqual({ modelName: 'claude-opus-5-5', reasoningLevel: 'high', source: 'live', canChange: true })
  })

  it('sends only the keys the user set when it requests a model change', async () => {
    const { helper } = startFakeHelper({ scenario: 'answer' })

    const receipt = await helper.request({
      operation: 'request_session_settings',
      payload: { sessionId: SESSION_ID, clientRequestId: REQUEST_ID, modelName: 'gpt-5.5' }
    })

    // The fake helper reports the wire keys it received in outcomeMessage.
    expect(receipt).toEqual({
      clientRequestId: REQUEST_ID,
      sessionId: SESSION_ID,
      state: 'pending',
      outcomeMessage: 'client_request_id,model_name,session_id'
    })
  })

  it('returns the refusal reason of a settings receipt', async () => {
    const { helper } = startFakeHelper({ scenario: 'answer' })

    const receipt = await helper.request({ operation: 'get_settings_receipt', payload: { clientRequestId: REQUEST_ID } })

    expect(receipt).toMatchObject({ state: 'refused', outcomeMessage: 'Credential missing.' })
  })

  it('keeps the error code when the helper fails a settings request', async () => {
    const { helper } = startFakeHelper({ scenario: 'reject-with-error' })

    const failure = await captureRejection(helper.request({ operation: 'list_models', payload: {} }))

    expect(failure).toBeInstanceOf(DesktopBridgeError)
    expect((failure as DesktopBridgeError).code).toBe('session_not_found')
  })
})
