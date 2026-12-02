/**
 * Answers one bridge invoke: checks the sender, validates the payload, and wraps the outcome in a
 * `BridgeResult`. Every session, catalog and session host handler goes through here, so these rules
 * live in one place (113.a.2.1 §6.6).
 *
 * This module imports only types from `electron`, so tests can load it without the Electron binary.
 */
import type { BrowserWindow, IpcMainInvokeEvent } from 'electron'
import type { z } from 'zod'
import { DesktopBridgeError, type BridgeResult, type DesktopError } from '../../shared/contract'

const INVALID_SENDER_MESSAGE = 'The request did not come from the Slo Desktop window.'
const INVALID_REQUEST_MESSAGE = 'The request does not match the bridge contract.'
const UNEXPECTED_ERROR_MESSAGE = 'Slo Desktop hit an unexpected error.'

/** Inputs for {@link answerBridgeRequest}. */
export interface AnswerBridgeRequestOptions<TValue> {
  /** The invoke being answered. Its sender must be the window's main frame. */
  readonly event: IpcMainInvokeEvent
  /** The only window whose main frame may call the channel. */
  readonly window: BrowserWindow
  /** Does the work. A thrown `DesktopBridgeError` keeps its code; any other error becomes `internal_error`. */
  readonly action: () => TValue | Promise<TValue>
}

/**
 * Runs one bridge request and returns its envelope. Never throws, because Electron flattens thrown
 * errors into strings.
 *
 * @param {AnswerBridgeRequestOptions<TValue>} options - The invoke, the window, and the work to do.
 * @returns {Promise<BridgeResult<TValue>>} `{ ok: true, value }` on success, or `{ ok: false, error }`
 * with `invalid_sender`, the thrown `DesktopBridgeError` code, or `internal_error`.
 */
export async function answerBridgeRequest<TValue>({
  event,
  window,
  action
}: AnswerBridgeRequestOptions<TValue>): Promise<BridgeResult<TValue>> {
  try {
    ensureWindowMainFrameSender({ event, window })
    return { ok: true, value: await action() }
  } catch (error: unknown) {
    return { ok: false, error: toDesktopError({ error }) }
  }
}

/**
 * Validates a bridge payload against its contract schema.
 *
 * @param {{ schema: TSchema; payload: unknown }} input - The schema and the raw payload from the renderer.
 * @returns {z.output<TSchema>} The parsed payload.
 * @throws {DesktopBridgeError} `invalid_request` when the payload does not match the schema.
 */
export function parseBridgeInput<TSchema extends z.ZodTypeAny>({
  schema,
  payload
}: {
  readonly schema: TSchema
  readonly payload: unknown
}): z.output<TSchema> {
  const parsed = schema.safeParse(payload)
  if (!parsed.success) {
    throw new DesktopBridgeError({ code: 'invalid_request', message: INVALID_REQUEST_MESSAGE })
  }
  return parsed.data
}

function ensureWindowMainFrameSender({
  event,
  window
}: {
  readonly event: IpcMainInvokeEvent
  readonly window: BrowserWindow
}): void {
  if (isWindowMainFrameSender({ event, window })) return
  throw new DesktopBridgeError({ code: 'invalid_sender', message: INVALID_SENDER_MESSAGE })
}

/**
 * True when the invoke came from the window's main frame.
 *
 * `WebFrameMain` wrapper objects are not documented as stable, so the frame is compared by its
 * routing id and process id rather than by object identity.
 */
function isWindowMainFrameSender({
  event,
  window
}: {
  readonly event: IpcMainInvokeEvent
  readonly window: BrowserWindow
}): boolean {
  const { senderFrame } = event
  const { mainFrame } = window.webContents
  return (
    event.sender === window.webContents &&
    senderFrame !== null &&
    senderFrame.routingId === mainFrame.routingId &&
    senderFrame.processId === mainFrame.processId
  )
}

/** Bridge errors keep their code. Anything else is logged in main and sent as a generic internal error. */
function toDesktopError({ error }: { readonly error: unknown }): DesktopError {
  if (error instanceof DesktopBridgeError) return { code: error.code, message: error.message }
  console.error('[slo-desktop] unexpected error in a bridge request', error)
  return { code: 'internal_error', message: UNEXPECTED_ERROR_MESSAGE }
}
