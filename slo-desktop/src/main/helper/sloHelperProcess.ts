/**
 * Owns the `slo desktop-helper` child process: request and response correlation, event routing,
 * timeouts and shutdown (113.a.2.1 §6.5). Wire shape lives in `helperContract.ts`.
 */
import { randomUUID } from 'node:crypto'
import { DesktopBridgeError, type DesktopError } from '../../shared/contract'
import { LineProcess, type ProcessCommand, type ProcessExit } from '../process/lineProcess'
import {
  decodeHelperResult,
  encodeHelperRequest,
  parseHelperFrame,
  type HelperEventFrame,
  type HelperOperation,
  type HelperPayload,
  type HelperResponse,
  type HelperResult
} from './helperContract'

/** A request without a response after this long fails with `helper_timeout`. */
export const HELPER_REQUEST_TIMEOUT_MS = 10_000

/** Time the helper has to exit after its stdin closes, before SIGTERM. */
export const HELPER_STOP_GRACE_MS = 2_000

/** Time the helper has to exit after SIGTERM, before SIGKILL. A stuck helper cannot hold up quit or reconnect. */
export const HELPER_KILL_GRACE_MS = 3_000

const HELPER_NAME = 'slo-helper'
const HELPER_UNAVAILABLE_MESSAGE = 'The Slo helper is not running.'
const HELPER_TIMEOUT_MESSAGE = 'The Slo helper did not answer in time.'
const UNEXPECTED_RESULT_MESSAGE = 'The Slo helper sent a response that does not match the contract.'

export type HelperCommand = ProcessCommand

/**
 * Returns the command that starts the helper. `SLO_DESKTOP_SLO_PATH` overrides the `slo` binary
 * looked up on PATH.
 */
export function defaultHelperCommand(): HelperCommand {
  return { executable: process.env.SLO_DESKTOP_SLO_PATH ?? 'slo', args: ['desktop-helper'] }
}

export interface SloHelperProcessOptions {
  readonly command: HelperCommand
  /** Receives every event frame, converted to camelCase. */
  readonly onEvent: (frame: HelperEventFrame) => void
  /** Receives each exit of the child, after pending requests have been rejected. */
  readonly onExit: (exit: ProcessExit) => void
  /** Receives each stderr chunk of the child as text, after it is forwarded to the log. */
  readonly onStderr?: (chunk: string) => void
}

export interface HelperRequestInput<TOperation extends HelperOperation> {
  readonly operation: TOperation
  readonly payload: HelperPayload<TOperation>
  /** Milliseconds before `helper_timeout`. Defaults to `HELPER_REQUEST_TIMEOUT_MS`. */
  readonly timeoutMs?: number
}

interface PendingHelperRequest {
  readonly timer: ReturnType<typeof setTimeout>
  readonly complete: (response: HelperResponse) => void
  readonly reject: (error: DesktopBridgeError) => void
}

/**
 * Runs the helper and matches its responses to requests.
 *
 * The helper is restarted only by an explicit `start()` call, never automatically. A helper that
 * exits rejects every pending request with `helper_unavailable`.
 */
export class SloHelperProcess {
  private readonly options: SloHelperProcessOptions
  private lineProcess: LineProcess | null = null
  private readonly pendingRequests = new Map<string, PendingHelperRequest>()

  constructor(options: SloHelperProcessOptions) {
    this.options = options
  }

  /**
   * Starts the helper unless it is already running. After an exit, calling `start()` again
   * spawns a new child.
   */
  start(): void {
    if (this.isRunning()) return
    this.lineProcess = new LineProcess({
      name: HELPER_NAME,
      command: this.options.command,
      onMessage: (message) => {
        this.receiveMessage(message)
      },
      onExit: (exit: ProcessExit) => {
        this.handleExit(exit)
      },
      onStderr: this.options.onStderr
    })
    this.lineProcess.start()
  }

  /**
   * Sends one request and resolves with its camelCase result.
   *
   * Rejects with `helper_unavailable` when the helper is not running, with `helper_timeout` when no
   * answer arrives within `timeoutMs` (10 seconds by default), and with the helper's own code when it
   * answers with an error.
   */
  request<TOperation extends HelperOperation>(input: HelperRequestInput<TOperation>): Promise<HelperResult<TOperation>> {
    return new Promise<HelperResult<TOperation>>((resolve, reject) => {
      const requestId = randomUUID()
      const frame = encodeHelperRequest({
        requestId,
        operation: input.operation,
        payload: input.payload
      })
      if (this.lineProcess?.writeMessage(frame) !== true) {
        reject(new DesktopBridgeError({ code: 'helper_unavailable', message: HELPER_UNAVAILABLE_MESSAGE }))
        return
      }
      const timer = setTimeout(() => {
        this.removePendingRequest(requestId)?.reject(
          new DesktopBridgeError({ code: 'helper_timeout', message: HELPER_TIMEOUT_MESSAGE })
        )
      }, input.timeoutMs ?? HELPER_REQUEST_TIMEOUT_MS)
      this.pendingRequests.set(requestId, {
        timer,
        reject,
        complete: (response) => {
          settleWithResponse({ operation: input.operation, response, resolve, reject })
        }
      })
    })
  }

  /**
   * Closes the helper's stdin, waits for it to exit, sends SIGTERM if it is still running after the
   * grace period, and sends SIGKILL if it still runs 3 seconds after that. Resolves once the helper
   * has exited.
   */
  async stop(): Promise<void> {
    await this.lineProcess?.stop({ graceMs: HELPER_STOP_GRACE_MS, killAfterMs: HELPER_KILL_GRACE_MS })
  }

  private isRunning(): boolean {
    return this.lineProcess?.isRunning() === true
  }

  private receiveMessage(message: unknown): void {
    const frame = parseHelperFrame(message)
    if (frame === null) {
      console.error(`[${HELPER_NAME}] dropped a frame that does not match the protocol`)
      return
    }
    switch (frame.kind) {
      case 'event':
        this.options.onEvent(frame.event)
        return
      case 'response':
        this.removePendingRequest(frame.response.requestId)?.complete(frame.response)
        return
    }
  }

  /** Forgets a pending request and stops its timer. Returns undefined when it already settled. */
  private removePendingRequest(requestId: string): PendingHelperRequest | undefined {
    const pending = this.pendingRequests.get(requestId)
    if (pending === undefined) return undefined
    clearTimeout(pending.timer)
    this.pendingRequests.delete(requestId)
    return pending
  }

  private handleExit(exit: ProcessExit): void {
    this.rejectAllPendingRequests({ code: 'helper_unavailable', message: HELPER_UNAVAILABLE_MESSAGE })
    this.options.onExit(exit)
  }

  private rejectAllPendingRequests(error: DesktopError): void {
    for (const requestId of [...this.pendingRequests.keys()]) {
      this.removePendingRequest(requestId)?.reject(new DesktopBridgeError(error))
    }
  }
}

/** Resolves or rejects one request from its response. Decoding failures become `internal_error`. */
function settleWithResponse<TOperation extends HelperOperation>(input: {
  readonly operation: TOperation
  readonly response: HelperResponse
  readonly resolve: (result: HelperResult<TOperation>) => void
  readonly reject: (error: DesktopBridgeError) => void
}): void {
  const { response } = input
  if (response.kind === 'error') {
    input.reject(new DesktopBridgeError(response.error))
    return
  }
  try {
    input.resolve(decodeHelperResult({ operation: input.operation, payload: response.payload }))
  } catch {
    // Logs the operation only. The payload may contain prompt text or history.
    console.error(`[${HELPER_NAME}] response to ${input.operation} does not match the contract`)
    input.reject(new DesktopBridgeError({ code: 'internal_error', message: UNEXPECTED_RESULT_MESSAGE }))
  }
}
