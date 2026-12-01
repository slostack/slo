import { DesktopErrorCodeSchema, type DesktopErrorCode } from '../../../shared/contract'

/**
 * Codes the helper returns only when it refused a prompt before it wrote a row. Only these
 * failures may put the draft back (113.a.2.2 §5.6). A resend creates a new clientMessageId, so a
 * prompt that might already be queued must never be sent again from the draft.
 */
const REFUSED_BEFORE_WRITE_CODES: readonly DesktopErrorCode[] = [
  'invalid_request',
  'unsupported_version',
  'unknown_operation',
  'frame_too_large',
  'invalid_prompt',
  'session_unavailable',
  'idempotency_conflict',
  'invalid_sender'
]

/**
 * Reads the stable error code from a bridge rejection. Electron can hand the renderer a copy of
 * the error rather than the class, so the code is read by shape and checked against the shared
 * enum. `instanceof DesktopBridgeError` would not be reliable across the context bridge.
 */
export function bridgeErrorCodeOf(error: unknown): DesktopErrorCode | undefined {
  if (typeof error !== 'object' || error === null || !('code' in error)) return undefined
  const parsed = DesktopErrorCodeSchema.safeParse(error.code)
  return parsed.success ? parsed.data : undefined
}

/** True when the helper refused the prompt before writing it. Any other rejection leaves the outcome unknown. */
export function isRefusedBeforeWrite(error: unknown): boolean {
  const code: DesktopErrorCode | undefined = bridgeErrorCodeOf(error)
  return code !== undefined && REFUSED_BEFORE_WRITE_CODES.includes(code)
}

/** The message of a rejection, for display. */
export function describeError(error: unknown): string {
  if (typeof error === 'object' && error !== null && 'message' in error && typeof error.message === 'string') {
    return error.message
  }
  return 'unknown error'
}
