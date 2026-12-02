import type {
  HostStartResult,
  NodeReferenceInput,
  PromptReceipt,
  SessionAvailability,
  SessionRef,
  SidebarSession,
  SloDesktopBridge
} from '../../../shared/contract'
import { isSameSessionRef } from '../nodes/sessionRef'
import type { ComposerSubmission } from '../chat/composer'
import type { PendingPromptState } from '../chat/chatTranscript'
import { bridgeErrorCodeOf, describeError, isRefusedBeforeWrite } from './bridgeErrors'
import { HEADLESS_SEND_REASON } from './composerAvailability'
import type { TranscriptBook } from './transcriptBook'

/**
 * What happened to one submitted prompt. The app decides the draft from it:
 * - `failed` and `not_sent`: no prompt row was written, so the draft comes back.
 * - `unknown`: a row may exist, so the draft stays out. The receipt settles the bubble later.
 */
export type PromptDispatchOutcome =
  | { readonly kind: 'delivered' }
  | { readonly kind: 'failed'; readonly message: string }
  | { readonly kind: 'unknown' }
  | { readonly kind: 'not_sent'; readonly message: string }

export interface PromptDispatcherOptions {
  readonly bridge: SloDesktopBridge
  readonly transcripts: TranscriptBook
  /** Called after each transcript change, so the chat re-renders the bubble. */
  readonly onTranscriptChange: () => void
}

export interface SendPromptRequest {
  readonly session: SidebarSession
  readonly submission: ComposerSubmission
}

type PromptRoute = (request: SendPromptRequest) => Promise<PromptDispatchOutcome>

const CANCELLED_START_MESSAGE: string = 'Starting the session was cancelled.'
const OWNED_ELSEWHERE_NOT_RUNNING_MESSAGE: string = 'The session is open in another Slo window and is not running.'
const PROMPT_NOT_RECEIVED_MESSAGE: string = 'Slo did not receive this prompt.'

/**
 * How long after a helper timeout the prompt's receipt is asked for once. The helper may still be
 * writing the row, and a receipt settles the bubble without waiting for Reconnect (113.a.2.2 §5.6 rule 6).
 */
export const RECEIPT_RECHECK_DELAY_MS: number = 5_000

/**
 * The one owner of the send decision (113.a.2.4 §6.1, §6.5; 113.a.2.2 §5.6). It picks a route by the
 * session's availability, moves the prompt's bubble through its states, and reports the outcome.
 * Every bridge call names the session's node (113.a.2.9 §6).
 *
 * - `live`: `sendPrompt` directly.
 * - `stopped`: resume the session, then send with the same `clientMessageId`, so a resend is idempotent.
 *   Only a local session gets here: the composer does not accept a stopped remote one.
 * - `headless`: never sent. The composer is disabled for it.
 */
export class PromptDispatcher {
  private readonly bridge: SloDesktopBridge
  private readonly transcripts: TranscriptBook
  private readonly onTranscriptChange: () => void
  /** One route per availability. A new availability fails to compile until it has a route. */
  private readonly routeByAvailability: Record<SessionAvailability, PromptRoute> = {
    live: (request: SendPromptRequest): Promise<PromptDispatchOutcome> => this.sendToRunningSession(request),
    headless: (): Promise<PromptDispatchOutcome> => Promise.resolve({ kind: 'not_sent', message: HEADLESS_SEND_REASON }),
    stopped: (request: SendPromptRequest): Promise<PromptDispatchOutcome> => this.resumeThenSend(request)
  }

  constructor({ bridge, transcripts, onTranscriptChange }: PromptDispatcherOptions) {
    this.bridge = bridge
    this.transcripts = transcripts
    this.onTranscriptChange = onTranscriptChange
  }

  send(request: SendPromptRequest): Promise<PromptDispatchOutcome> {
    return this.routeByAvailability[request.session.availability](request)
  }

  /**
   * Asks the node's helper for the receipt of every prompt on that node whose outcome was unknown
   * (113.a.2.2 §5.6 rule 6). The local node settles after Reconnect; a remote node settles when it
   * returns (113.a.2.9 §7.4). A prompt the helper never received becomes `failed`.
   */
  async reconcileUnknownPrompts({ nodeId }: NodeReferenceInput): Promise<void> {
    for (const session of this.transcripts.sessionRefs()) {
      if (session.nodeId !== nodeId) continue
      const unknownIds: string[] = this.transcripts.transcriptFor(session).unknownPendingPromptIds()
      for (const clientMessageId of unknownIds) {
        await this.settlePrompt({ session, clientMessageId })
      }
    }
  }

  /**
   * Asks for the receipt of each prompt that history just replaced while its outcome was open. The
   * history row exists, so the receipt gives the state the bubble should show.
   */
  async settleReplacedPrompts({
    session,
    clientMessageIds
  }: {
    readonly session: SessionRef
    readonly clientMessageIds: readonly string[]
  }): Promise<void> {
    for (const clientMessageId of clientMessageIds) {
      await this.settlePrompt({ session, clientMessageId })
    }
  }

  private async sendToRunningSession({ session, submission }: SendPromptRequest): Promise<PromptDispatchOutcome> {
    this.addPendingPrompt({ session, submission, state: 'sending' })
    return this.deliver({ session, submission })
  }

  private async resumeThenSend({ session, submission }: SendPromptRequest): Promise<PromptDispatchOutcome> {
    this.addPendingPrompt({ session, submission, state: 'starting' })
    let startResult: HostStartResult
    try {
      startResult = await this.bridge.resumeSession({ sessionId: session.sessionId, nodeId: session.nodeId })
    } catch (error: unknown) {
      // Resume writes no prompt row, so a failed start is safe to retry from the draft.
      return this.failPrompt({ session, clientMessageId: submission.clientMessageId, message: describeError(error) })
    }
    return this.sendAfterStart({ session, submission, startResult })
  }

  private async sendAfterStart({
    session,
    submission,
    startResult
  }: {
    readonly session: SessionRef
    readonly submission: ComposerSubmission
    readonly startResult: HostStartResult
  }): Promise<PromptDispatchOutcome> {
    const clientMessageId: string = submission.clientMessageId
    switch (startResult.outcome) {
      case 'ready':
        this.updatePending({ session, clientMessageId, state: 'sending' })
        return this.deliver({ session, submission })
      case 'owned_elsewhere':
        return this.sendWhenNowLive({ session, submission })
      case 'failed':
        return this.failPrompt({ session, clientMessageId, message: startResult.message })
      case 'cancelled':
        return this.failPrompt({ session, clientMessageId, message: CANCELLED_START_MESSAGE })
    }
  }

  /** Another process owns the session. It may have become live since, so list again before sending. */
  private async sendWhenNowLive({
    session,
    submission
  }: {
    readonly session: SessionRef
    readonly submission: ComposerSubmission
  }): Promise<PromptDispatchOutcome> {
    const clientMessageId: string = submission.clientMessageId
    let sessions: readonly SidebarSession[]
    try {
      sessions = await this.bridge.listSessions()
    } catch (error: unknown) {
      return this.failPrompt({ session, clientMessageId, message: describeError(error) })
    }
    const owner: SidebarSession | undefined = sessions.find((candidate: SidebarSession): boolean =>
      isSameSessionRef({ left: candidate, right: session })
    )
    if (owner?.availability !== 'live') {
      return this.failPrompt({ session, clientMessageId, message: OWNED_ELSEWHERE_NOT_RUNNING_MESSAGE })
    }
    this.updatePending({ session, clientMessageId, state: 'sending' })
    return this.deliver({ session, submission })
  }

  /** One `sendPrompt` call. A retry reuses the same `clientMessageId`, so the helper answers with the same receipt. */
  private async deliver({ session, submission }: { readonly session: SessionRef; readonly submission: ComposerSubmission }): Promise<PromptDispatchOutcome> {
    const clientMessageId: string = submission.clientMessageId
    let receipt: PromptReceipt
    try {
      receipt = await this.bridge.sendPrompt({
        sessionId: session.sessionId,
        nodeId: session.nodeId,
        clientMessageId,
        text: submission.text
      })
    } catch (error: unknown) {
      return this.settleDeliveryError({ session, clientMessageId, error })
    }
    this.updatePending({ session, clientMessageId, state: receipt.state, message: receipt.cancelReason })
    return { kind: 'delivered' }
  }

  /**
   * A refusal from before the write fails the prompt, and its draft comes back. Any other rejection
   * (an unreachable helper, a node that is not connected, an internal error, a response that did not
   * parse) may have written a row, so the bubble is `unknown` and the draft stays out. A timeout also
   * schedules one receipt query.
   */
  private settleDeliveryError({
    session,
    clientMessageId,
    error
  }: {
    readonly session: SessionRef
    readonly clientMessageId: string
    readonly error: unknown
  }): PromptDispatchOutcome {
    if (isRefusedBeforeWrite(error)) {
      return this.failPrompt({ session, clientMessageId, message: describeError(error) })
    }
    this.updatePending({ session, clientMessageId, state: 'unknown' })
    if (bridgeErrorCodeOf(error) === 'helper_timeout') this.scheduleReceiptRecheck({ session, clientMessageId })
    return { kind: 'unknown' }
  }

  /** One receipt query after a delay. A prompt that is no longer unknown by then needs no query. */
  private scheduleReceiptRecheck({ session, clientMessageId }: { readonly session: SessionRef; readonly clientMessageId: string }): void {
    setTimeout((): void => {
      const isStillUnknown: boolean = this.transcripts.transcriptFor(session).unknownPendingPromptIds().includes(clientMessageId)
      if (isStillUnknown) void this.settlePrompt({ session, clientMessageId })
    }, RECEIPT_RECHECK_DELAY_MS)
  }

  private failPrompt({
    session,
    clientMessageId,
    message
  }: {
    readonly session: SessionRef
    readonly clientMessageId: string
    readonly message: string
  }): PromptDispatchOutcome {
    this.updatePending({ session, clientMessageId, state: 'failed', message })
    return { kind: 'failed', message }
  }

  /** Asks the node's helper for one prompt's receipt and shows its state. Only "not found" is an answer that fails the prompt. */
  private async settlePrompt({ session, clientMessageId }: { readonly session: SessionRef; readonly clientMessageId: string }): Promise<void> {
    try {
      const receipt: PromptReceipt = await this.bridge.getPromptReceipt({ clientMessageId, nodeId: session.nodeId })
      this.updatePending({ session, clientMessageId, state: receipt.state, message: receipt.cancelReason })
    } catch (error: unknown) {
      // Any other error leaves the bubble as it is; the next Reconnect or history update asks again.
      if (bridgeErrorCodeOf(error) === 'prompt_not_found') {
        this.updatePending({ session, clientMessageId, state: 'failed', message: PROMPT_NOT_RECEIVED_MESSAGE })
      }
    }
  }

  private addPendingPrompt({
    session,
    submission,
    state
  }: {
    readonly session: SessionRef
    readonly submission: ComposerSubmission
    readonly state: PendingPromptState
  }): void {
    this.transcripts.transcriptFor(session).addPendingPrompt({
      clientMessageId: submission.clientMessageId,
      text: submission.text,
      state
    })
    this.onTranscriptChange()
  }

  private updatePending({
    session,
    clientMessageId,
    state,
    message
  }: {
    readonly session: SessionRef
    readonly clientMessageId: string
    readonly state: PendingPromptState
    readonly message?: string | null
  }): void {
    this.transcripts.transcriptFor(session).updatePendingPrompt({ clientMessageId, state, message })
    this.onTranscriptChange()
  }
}
