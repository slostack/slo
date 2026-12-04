/**
 * Scripted stand-in for `slo desktop-helper`, speaking the wire shape of
 * slo/src/desktop/protocol.py. Run as `node fake-helper.mjs <scenario>`.
 *
 *   answer              replies to every operation; follow_session_history also emits one event frame;
 *                       send_prompt queues the prompt in this process and get_prompt_receipt reads it back
 *   reject-with-error   replies to every request with a session_not_found error
 *   silent              reads requests, never replies, exits when stdin closes
 *   exit-mid-request    exits with code 3 when the first request arrives
 *   exit-75             exits with code 75 when the first request arrives, after the stderr line of a helper that
 *                       finds another desktop helper running (113.a.2.11 §3)
 *   exit-73             exits with code 73 at once, after the stderr line of a helper that cannot create its
 *                       instance lock (113.a.2.11 §3)
 *   ignore-stdin-close  never replies and keeps running after stdin closes (forces SIGTERM)
 *   leak-stdout         exits when stdin closes, but a grandchild keeps the stdout pipe open for a few seconds
 *   (answer also serves workspace_read: one chunk whose text names the path, so a test sees which helper read it)
 *   sign-in             answers the provider sign-in operations; start_provider_sign_in also emits one browser
 *                       authentication_update that carries an https authorization_page_url (113.a.2.8 §9.2)
 */
import { spawn } from 'node:child_process'
import { createHash } from 'node:crypto'
import readline from 'node:readline'

const scenario = process.argv[2] ?? 'answer'
const SUBSCRIPTION_ID = '9b8a7f6e-5d4c-4b3a-8291-0f1e2d3c4b5a'

const LIVE_SESSION_SUMMARY = {
  session_id: '6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f',
  label: 'Refactor parser',
  project_path: '/Users/dev/app',
  project_name: 'app',
  updated_at: '2026-11-28T09:00:00Z',
  availability: 'live',
  activity: 'working'
}

const MODEL_OPTION = {
  model_name: 'claude-opus-5-5',
  display_name: 'Claude Opus 5.5',
  provider: 'anthropic',
  reasoning_levels: ['low', 'high'],
  default_reasoning_level: 'high'
}

const SIGN_IN_AUTHORIZE_URL = 'https://auth.example.test/oauth/authorize?client_id=slo&state=one-time-state'

const SIGN_IN_PROVIDER_ROW = {
  provider: 'anthropic',
  display_name: 'Anthropic',
  methods: ['browser_authorization', 'api_key'],
  state: 'signed_out',
  source: null,
  auth_type: null,
  subject: null,
  expires_at: null,
  notice: null
}

const PROMPT_WIRE_FIELDS = ['client_message_id', 'session_id', 'text']

/** Prompts this helper process took, by client message id. A receipt can only come from the process that took the prompt. */
const promptReceiptsByClientMessageId = new Map()

const lineReader = readline.createInterface({ input: process.stdin })

// The real helper takes its lock before it reads anything, so this exit does not wait for a request.
if (scenario === 'exit-73') exitBecauseLockIsUnavailable()

lineReader.on('line', (line) => handleLine(line))
lineReader.on('close', () => {
  if (scenario === 'ignore-stdin-close') setInterval(() => {}, 60_000)
  if (scenario === 'leak-stdout') leakStdoutAndExit()
})

/** The second desktop helper of an OS user says why on stderr and exits 75 without any stdout (113.a.2.11 §3). */
function exitBecauseAnotherHelperRuns() {
  process.stderr.write('slo desktop-helper: another desktop helper is already running (pid 4242)\n', () => {
    process.exit(75)
  })
}

/** A helper that cannot create its instance lock says why on stderr and exits 73 without any stdout (113.a.2.11 §3). */
function exitBecauseLockIsUnavailable() {
  process.stderr.write(
    'slo desktop-helper: cannot take the instance lock /home/dev/.slo/run/desktop-helper.lock: Permission denied\n',
    () => {
      process.exit(73)
    }
  )
}

/** The grandchild inherits this process's stdout, so the pipe stays open after this process exits. */
function leakStdoutAndExit() {
  spawn(process.execPath, ['-e', 'setTimeout(() => {}, 4000)'], { stdio: ['ignore', 'inherit', 'inherit'] })
  process.exit(0)
}

function handleLine(line) {
  const request = JSON.parse(line)
  if (scenario === 'exit-mid-request') process.exit(3)
  if (scenario === 'exit-75') exitBecauseAnotherHelperRuns()
  if (scenario === 'silent' || scenario === 'ignore-stdin-close') return
  if (scenario === 'reject-with-error') {
    writeFrame(errorResponse(request, 'session_not_found', 'Session was not found.'))
    return
  }
  if (scenario === 'sign-in') {
    answerSignIn(request)
    return
  }
  answer(request)
}

/**
 * The sign-in scenario echoes the attempt id it was sent, so an update always belongs to the attempt
 * the test started. The authorize URL is fixed text: it stands in for the provider's page.
 */
function answerSignIn(request) {
  switch (request.operation) {
    case 'start_provider_sign_in':
      writeFrame(okResponse(request, {}))
      writeFrame({
        protocol_version: 1,
        subscription_id: request.payload.attempt_id,
        event: 'authentication_update',
        payload: {
          attempt_id: request.payload.attempt_id,
          provider: request.payload.provider,
          method: 'browser_authorization',
          stage: 'browser_authorization',
          authorization_page_url: SIGN_IN_AUTHORIZE_URL,
          redirect_uri: 'http://127.0.0.1:53692/callback'
        }
      })
      return
    case 'submit_authorization_response':
    case 'cancel_provider_sign_in':
      writeFrame(okResponse(request, {}))
      return
    case 'list_provider_authentications':
      writeFrame(okResponse(request, { providers: [SIGN_IN_PROVIDER_ROW] }))
      return
    default:
      writeFrame(errorResponse(request, 'unknown_operation', 'Operation is not scripted.'))
  }
}

function answer(request) {
  switch (request.operation) {
    case 'list_sessions':
      writeFrame(okResponse(request, { sessions: [LIVE_SESSION_SUMMARY] }))
      return
    case 'read_session_history':
      writeFrame(okResponse(request, historyPage(request.payload)))
      return
    case 'follow_session_history':
      writeFrame(okResponse(request, { subscription_id: SUBSCRIPTION_ID }))
      writeFrame({
        protocol_version: 1,
        subscription_id: SUBSCRIPTION_ID,
        event: 'history_events',
        payload: { kind: 'history_events', page: historyPage(request.payload), error: null }
      })
      return
    case 'stop_following':
      writeFrame(okResponse(request, {}))
      return
    case 'send_prompt':
      answerSendPrompt(request)
      return
    case 'get_prompt_receipt':
      answerGetPromptReceipt(request)
      return
    case 'list_models':
      writeFrame(okResponse(request, { models: [MODEL_OPTION] }))
      return
    case 'get_session_settings':
      writeFrame(okResponse(request, { model_name: 'claude-opus-5-5', reasoning_level: 'high', source: 'live', can_change: true }))
      return
    case 'request_session_settings':
      // Echoes whether the optional keys were present, so a test proves unset keys are omitted.
      writeFrame(
        okResponse(request, {
          client_request_id: request.payload.client_request_id,
          session_id: request.payload.session_id,
          state: 'pending',
          outcome_message: Object.keys(request.payload).sort().join(',')
        })
      )
      return
    case 'workspace_read':
      answerWorkspaceRead(request)
      return
    case 'get_settings_receipt':
      writeFrame(
        okResponse(request, {
          client_request_id: request.payload.client_request_id,
          session_id: LIVE_SESSION_SUMMARY.session_id,
          state: 'refused',
          outcome_message: 'Credential missing.'
        })
      )
      return
    default:
      writeFrame(errorResponse(request, 'unknown_operation', 'Operation is not scripted.'))
  }
}

/**
 * Queues a prompt and answers with its receipt. Like the real helper, it refuses a payload with a field it
 * does not know, so a desktop-only field such as `node_id` would fail here. A resend returns the first receipt.
 */
function answerSendPrompt(request) {
  const hasOnlyWireFields = Object.keys(request.payload).sort().join(',') === PROMPT_WIRE_FIELDS.join(',')
  if (!hasOnlyWireFields) {
    writeFrame(errorResponse(request, 'invalid_request', 'Request does not match the protocol.'))
    return
  }
  const clientMessageId = request.payload.client_message_id
  if (!promptReceiptsByClientMessageId.has(clientMessageId)) {
    promptReceiptsByClientMessageId.set(clientMessageId, {
      client_message_id: clientMessageId,
      session_id: request.payload.session_id,
      state: 'queued',
      message_index: promptReceiptsByClientMessageId.size + 1,
      cancel_reason: null
    })
  }
  writeFrame(okResponse(request, promptReceiptsByClientMessageId.get(clientMessageId)))
}

/**
 * Answers one workspace chunk with the whole (tiny) file. Like the real helper it refuses a key it does not know,
 * so a desktop-only `node_id` would fail here.
 */
function answerWorkspaceRead(request) {
  const hasOnlyWireFields = Object.keys(request.payload).sort().join(',') === 'max_bytes,offset_bytes,path,session_id'
  if (!hasOnlyWireFields) {
    writeFrame(errorResponse(request, 'invalid_request', 'Request does not match the protocol.'))
    return
  }
  const bytes = Buffer.from(`read by fake-helper: ${request.payload.path}\n`, 'utf8')
  writeFrame(
    okResponse(request, {
      path: request.payload.path,
      version: { mtime_ns: '1764840000123456789', size_bytes: bytes.length, sha256: createHash('sha256').update(bytes).digest('hex') },
      total_bytes: bytes.length,
      offset_bytes: 0,
      chunk_base64: bytes.toString('base64'),
      is_last: true,
      is_binary: false,
      read_only_reason: null,
      line_ending: 'lf'
    })
  )
}

/** Answers with the prompt's receipt, now `answered`, or `prompt_not_found` when this process never took the prompt. */
function answerGetPromptReceipt(request) {
  const receipt = promptReceiptsByClientMessageId.get(request.payload.client_message_id)
  if (receipt === undefined) {
    writeFrame(errorResponse(request, 'prompt_not_found', 'Prompt was not found.'))
    return
  }
  writeFrame(okResponse(request, { ...receipt, state: 'answered' }))
}

/** Echoes the requested session and sequence so the test proves the request was snake_case. */
function historyPage(payload) {
  return {
    session_id: payload.session_id,
    events: [
      {
        event_id: 'evt-4',
        sequence: payload.after_sequence + 1,
        turn_id: 'turn-1',
        iteration: 0,
        kind: 'assistant_delta',
        recorded_at: '2026-11-28T09:00:00Z',
        text: 'café',
        delta_kind: 'answer',
        block_id: 'block-1',
        tool_name: null,
        tool_call_id: null,
        tool_input_preview: null,
        tool_output: null,
        error_message: null,
        channel_message_id: null
      }
    ],
    last_sequence: payload.after_sequence + 1,
    revision: 'rev-1',
    earlier_omitted: false
  }
}

function okResponse(request, payload) {
  return { protocol_version: 1, request_id: request.request_id, outcome: 'ok', payload }
}

function errorResponse(request, code, message) {
  return { protocol_version: 1, request_id: request.request_id, outcome: 'error', error: { code, message } }
}

/**
 * Writes one frame. When the frame contains "é", the write is split inside that character's
 * two UTF-8 bytes, so the desktop must reassemble a multi-byte character across chunks.
 */
function writeFrame(frame) {
  const line = Buffer.from(`${JSON.stringify(frame)}\n`, 'utf8')
  const accentOffset = line.indexOf('é')
  if (accentOffset === -1) {
    process.stdout.write(line)
    return
  }
  process.stdout.write(line.subarray(0, accentOffset + 1))
  setTimeout(() => process.stdout.write(line.subarray(accentOffset + 1)), 10)
}
