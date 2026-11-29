import type { SessionRef, SessionSettings, SettingsReceipt, SloDesktopBridge } from '../../../shared/contract'
import { describeError } from '../app/bridgeErrors'
import { isSameSessionRef } from '../nodes/sessionRef'
import type { PendingSettingsChange, SettingsChoice } from './settingsChips'

/** How often a pending change is re-checked (113.a.2.5 §5.9). */
export const SETTINGS_RECEIPT_POLL_INTERVAL_MS: number = 1_000
/** How long a pending change is followed before the tracker stops asking. */
export const SETTINGS_RECEIPT_GIVE_UP_MS: number = 120_000

const CANCELLED_NOTICE: string = 'The session stopped before the change applied.'

export interface SettingsChangeTimings {
  readonly pollIntervalMs: number
  readonly giveUpAfterMs: number
}

const PRODUCTION_TIMINGS: SettingsChangeTimings = {
  pollIntervalMs: SETTINGS_RECEIPT_POLL_INTERVAL_MS,
  giveUpAfterMs: SETTINGS_RECEIPT_GIVE_UP_MS
}

export interface AcknowledgeSettingsLineOptions {
  /** The session whose settings line arrived. A line of another session (or node) never ends this change. */
  readonly session: SessionRef
  /** The values the owner reported. Null means the line did not say. */
  readonly line: { readonly modelName: string | null; readonly reasoningLevel: string | null }
  readonly onApplied: () => void | Promise<void>
}

export interface SettingsChangeTrackerOptions {
  readonly bridge: SloDesktopBridge
  /** Called with the change while it is pending, and with null once it is no longer pending. */
  readonly onChange: (pending: PendingSettingsChange | null) => void
  /**
   * Called when the owner applied the change. The pending mark is cleared after this settles, so the
   * caller can re-read the settings first and the chip never flashes the old value.
   */
  readonly onSettled: (receipt: SettingsReceipt) => void | Promise<void>
  /** Shows a short message for a refusal, a cancellation or a failed request. */
  readonly onNotice: (message: string) => void
  readonly timings?: SettingsChangeTimings
}

/**
 * Requests one settings change and follows it until Slo answers (113.a.2.5 §5.9). Only the newest
 * request is tracked: a new `request` or `stopTracking` ends the previous one. Every bridge call names
 * the session's node (113.a.2.9 §6).
 */
export class SettingsChangeTracker {
  private readonly bridge: SloDesktopBridge
  private readonly onChange: SettingsChangeTrackerOptions['onChange']
  private readonly onSettled: SettingsChangeTrackerOptions['onSettled']
  private readonly onNotice: SettingsChangeTrackerOptions['onNotice']
  private readonly timings: SettingsChangeTimings
  /** Bumped by every request and stop. An answer that carries an older number is dropped. */
  private generation: number = 0
  private current: PendingSettingsChange | null = null
  private hasGivenUp: boolean = false
  private wakeSleep: (() => void) | null = null

  constructor({ bridge, onChange, onSettled, onNotice, timings = PRODUCTION_TIMINGS }: SettingsChangeTrackerOptions) {
    this.bridge = bridge
    this.onChange = onChange
    this.onSettled = onSettled
    this.onNotice = onNotice
    this.timings = timings
  }

  /**
   * Sends the request and starts following it. Resolves once the helper answered the request;
   * following continues in the background.
   */
  async request({ session, choice }: { readonly session: SessionRef; readonly choice: SettingsChoice }): Promise<void> {
    this.stopTracking()
    const generation: number = this.generation
    const requestedSession: SessionRef = { nodeId: session.nodeId, sessionId: session.sessionId }
    this.current = { session: requestedSession, choice }
    this.onChange(this.current)
    const receipt: SettingsReceipt | null = await this.sendRequest({ session: requestedSession, choice, generation })
    if (receipt === null) return
    if (receipt.state !== 'pending') {
      await this.settle({ receipt, generation })
      return
    }
    void this.followUntilAnswered({ session: requestedSession, receipt, generation })
  }

  /** Ends the current request's tracking. The pending mark is left to the caller. */
  stopTracking(): void {
    this.generation += 1
    this.hasGivenUp = false
    this.wakeSleep?.()
  }

  /**
   * Ends the pending change once the chat shows its settings line (113.a.2.7 §4). The line counts only
   * when it carries every value that was asked for. `onApplied` runs first, so the caller can re-read
   * the settings and the chip never flashes the old value.
   */
  async acknowledgeSettingsLine({ session, line, onApplied }: AcknowledgeSettingsLineOptions): Promise<void> {
    const pending: PendingSettingsChange | null = this.current
    if (pending === null || !isSameSessionRef({ left: pending.session, right: session })) return
    const { modelName, reasoningLevel } = pending.choice
    if (modelName !== undefined && modelName !== line.modelName) return
    if (reasoningLevel !== undefined && reasoningLevel !== line.reasoningLevel) return
    this.stopTracking()
    const generation: number = this.generation
    await onApplied()
    // A newer request may have started while onApplied ran; it owns the mark now.
    if (generation === this.generation) this.clearPending()
  }

  /**
   * Clears a pending mark whose polling gave up once a settings read shows the requested value.
   * A read before the give-up does nothing: polling still answers.
   */
  reconcile({ session, settings }: { readonly session: SessionRef; readonly settings: SessionSettings }): void {
    const pending: PendingSettingsChange | null = this.current
    if (pending === null || !this.hasGivenUp || !isSameSessionRef({ left: pending.session, right: session })) return
    const { modelName, reasoningLevel } = pending.choice
    const modelMatches: boolean = modelName === undefined || modelName === settings.modelName
    const levelMatches: boolean = reasoningLevel === undefined || reasoningLevel === settings.reasoningLevel
    if (modelMatches && levelMatches) this.clearPending()
  }

  /**
   * Sends the request. Returns null when it failed (the pending mark is cleared and the user told why)
   * or when a newer request or a stop made this one obsolete.
   */
  private async sendRequest({
    session,
    choice,
    generation
  }: {
    readonly session: SessionRef
    readonly choice: SettingsChoice
    readonly generation: number
  }): Promise<SettingsReceipt | null> {
    try {
      const receipt: SettingsReceipt = await this.bridge.requestSessionSettings({
        sessionId: session.sessionId,
        nodeId: session.nodeId,
        clientRequestId: crypto.randomUUID(),
        ...choice
      })
      return generation === this.generation ? receipt : null
    } catch (error: unknown) {
      if (generation !== this.generation) return null
      this.clearPending()
      this.onNotice(`Could not change ${describeChoice({ choice })}: ${describeError(error)}`)
      return null
    }
  }

  private async followUntilAnswered({
    session,
    receipt,
    generation
  }: {
    readonly session: SessionRef
    readonly receipt: SettingsReceipt
    readonly generation: number
  }): Promise<void> {
    const deadline: number = Date.now() + this.timings.giveUpAfterMs
    let latest: SettingsReceipt = receipt
    while (latest.state === 'pending') {
      if (Date.now() >= deadline) {
        this.hasGivenUp = true
        return
      }
      await this.sleep()
      if (generation !== this.generation) return
      try {
        latest = await this.bridge.getSettingsReceipt({ clientRequestId: latest.clientRequestId, nodeId: session.nodeId })
      } catch (error: unknown) {
        if (generation !== this.generation) return
        this.clearPending()
        this.onNotice(`Could not check the settings change: ${describeError(error)}`)
        return
      }
      if (generation !== this.generation) return
    }
    await this.settle({ receipt: latest, generation })
  }

  private async settle({ receipt, generation }: { readonly receipt: SettingsReceipt; readonly generation: number }): Promise<void> {
    switch (receipt.state) {
      case 'applied':
        await this.onSettled(receipt)
        break
      case 'refused':
        this.onNotice(receipt.outcomeMessage ?? 'Slo refused the change.')
        break
      case 'cancelled':
        this.onNotice(CANCELLED_NOTICE)
        break
      case 'superseded':
      case 'pending':
        break
    }
    // A newer request may have started while onSettled ran; it owns the mark now.
    if (generation === this.generation) this.clearPending()
  }

  private clearPending(): void {
    this.current = null
    this.hasGivenUp = false
    this.onChange(null)
  }

  private sleep(): Promise<void> {
    return new Promise<void>((resolve: () => void): void => {
      const timerId: ReturnType<typeof setTimeout> = setTimeout(done, this.timings.pollIntervalMs)
      const wake = (): void => done()
      function done(): void {
        clearTimeout(timerId)
        resolve()
      }
      this.wakeSleep = wake
    })
  }
}

function describeChoice({ choice }: { readonly choice: SettingsChoice }): string {
  return choice.modelName === undefined ? 'the reasoning level' : 'the model'
}
