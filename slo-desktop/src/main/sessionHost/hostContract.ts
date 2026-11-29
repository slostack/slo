/**
 * The only module that knows the session host's wire shape (113.a.2.4 §7.1,
 * slo/src/agents/slo_agent/session_host/protocol.py).
 *
 * Frames are one JSON object per line: host → main on the host's stdout, main → host on its stdin.
 * Every frame carries `protocol_version` and `frame`. Fields are snake_case on the wire and
 * camelCase everywhere else, so `parseHostFrame` converts them.
 */
import { z } from 'zod'
import { SessionIdSchema } from '../../shared/contract'

/** Version written into every frame and checked on every frame from the host. */
export const HOST_PROTOCOL_VERSION = 1

/** Codes a host may report in `failed`. The desktop adds its own codes in the supervisor. */
export const HOST_FAILURE_CODES = [
  'session_build_failed',
  'workdir_invalid',
  'session_not_found',
  'channel_unavailable'
] as const

/** Reasons a host may give in `stopped`. */
export const HOST_STOP_REASONS = ['shutdown_requested', 'stdin_closed', 'signal', 'lease_lost'] as const

export type HostFailureCode = (typeof HOST_FAILURE_CODES)[number]
export type HostStopReason = (typeof HOST_STOP_REASONS)[number]

const ProtocolVersionSchema = z.literal(HOST_PROTOCOL_VERSION)

const WireReadyFrameSchema = z.object({
  protocol_version: ProtocolVersionSchema,
  frame: z.literal('ready'),
  session_id: SessionIdSchema,
  owner_id: z.string().min(1)
})

const WireOwnedElsewhereFrameSchema = z.object({
  protocol_version: ProtocolVersionSchema,
  frame: z.literal('owned_elsewhere'),
  session_id: SessionIdSchema
})

const WireFailedFrameSchema = z.object({
  protocol_version: ProtocolVersionSchema,
  frame: z.literal('failed'),
  code: z.enum(HOST_FAILURE_CODES),
  message: z.string()
})

const WireStoppedFrameSchema = z.object({
  protocol_version: ProtocolVersionSchema,
  frame: z.literal('stopped'),
  reason: z.enum(HOST_STOP_REASONS)
})

const WireHostFrameSchema = z.discriminatedUnion('frame', [
  WireReadyFrameSchema,
  WireOwnedElsewhereFrameSchema,
  WireFailedFrameSchema,
  WireStoppedFrameSchema
])

type WireHostFrame = z.infer<typeof WireHostFrameSchema>

/** A frame from the host, in camelCase. `kind` names the frame. */
export type HostFrame =
  | { readonly kind: 'ready'; readonly sessionId: string; readonly ownerId: string }
  | { readonly kind: 'owned_elsewhere'; readonly sessionId: string }
  | { readonly kind: 'failed'; readonly code: HostFailureCode; readonly message: string }
  | { readonly kind: 'stopped'; readonly reason: HostStopReason }

/** The only frame main sends to a host. */
export interface HostShutdownFrame {
  readonly protocol_version: typeof HOST_PROTOCOL_VERSION
  readonly frame: 'shutdown'
}

/**
 * Converts one parsed stdout line into a host frame.
 *
 * Returns null when the line matches no frame of the protocol. Callers drop it and log only that a
 * frame was dropped, never its content.
 *
 * @param {unknown} value - One parsed JSON line from the host's stdout.
 * @returns {HostFrame | null} The camelCase frame, or null when the line breaks the protocol.
 */
export function parseHostFrame(value: unknown): HostFrame | null {
  const parsed = WireHostFrameSchema.safeParse(value)
  return parsed.success ? toHostFrame(parsed.data) : null
}

/**
 * Builds the `shutdown` frame that asks a host to stop its session.
 *
 * @returns {HostShutdownFrame} The frame to write to the host's stdin as one JSON line.
 */
export function encodeHostShutdownFrame(): HostShutdownFrame {
  return { protocol_version: HOST_PROTOCOL_VERSION, frame: 'shutdown' }
}

function toHostFrame(wire: WireHostFrame): HostFrame {
  switch (wire.frame) {
    case 'ready':
      return { kind: 'ready', sessionId: wire.session_id, ownerId: wire.owner_id }
    case 'owned_elsewhere':
      return { kind: 'owned_elsewhere', sessionId: wire.session_id }
    case 'failed':
      return { kind: 'failed', code: wire.code, message: wire.message }
    case 'stopped':
      return { kind: 'stopped', reason: wire.reason }
  }
}
