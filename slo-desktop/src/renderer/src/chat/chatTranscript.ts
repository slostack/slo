import type { CommandStatus, HistoryEventView, HistoryPage, PromptReceiptState, ToolFileChange } from '../../../shared/contract'

/**
 * The chat fold (113.a.2.1 §5.6). It turns ordered history events into user entries and
 * assistant turns. Only history feeds it; nothing here is stored.
 *
 * Stored shapes this fold relies on (verified in the Slo agent, not assumed):
 * - `assistant_delta.deltaKind` is one of `thinking_start|thinking_delta|thinking_end|text_start|text_delta|text_end`
 *   (`slo/src/agents/slo_agent/agent.py`, `assistant_chunk_normalizer.py`).
 * - `*_end` events carry the block's final text (`content`), which can be the whole message.
 * - `tool_output_update.text` is a full snapshot of the output so far (`ToolOutputUpdateDAO.content_snapshot`).
 *
 * Pending prompts (113.a.2.2 §5.6): the desktop shows its own prompt at once, as a pending bubble
 * keyed by its `clientMessageId`. The `user_message` whose `channelMessageId` is that id replaces
 * the bubble in place, so one prompt never shows twice.
 */

export type ChatEntry =
  | UserChatEntry
  | PendingUserChatEntry
  | AssistantChatTurn
  | CommandResultChatEntry
  | SettingsLineChatEntry
  | ClearedChatEntry

/** How a command entry stands: `running` from its start event until its record ends it (113.a.2.7 §3). */
export type CommandEntryStatus = CommandStatus | 'running'

/** The result of a slash command (113.a.2.6 §6.2). `text` is Markdown, shown sanitized. Empty while `running`. */
export interface CommandResultChatEntry {
  readonly kind: 'command-result'
  readonly key: string
  readonly text: string
  readonly status: CommandEntryStatus
  /** The command as typed, for the running label. */
  readonly commandLine: string
  /** Id of the prompt row that carried the command. The record finds its running entry by it. */
  readonly channelMessageId: string | null
  /** `recordedAt` of the start event, the origin of the elapsed time. Null once the entry did not start from a start event. */
  readonly startedAt: string | null
}

/** The divider a model or reasoning change leaves (113.a.2.7 §4). A null value means history did not say. */
export interface SettingsLineChatEntry {
  readonly kind: 'settings-line'
  readonly key: string
  readonly previousModelName: string | null
  readonly previousReasoningLevel: string | null
  readonly modelName: string | null
  readonly reasoningLevel: string | null
}

/** The divider `/clear` leaves where it hid the earlier entries (113.a.2.6 §6.1). */
export interface ClearedChatEntry {
  readonly kind: 'cleared'
  readonly key: string
}

/** Where a desktop prompt stands. `failed` carries a message; every other state has none. */
export type PendingPromptState = 'starting' | 'sending' | PromptReceiptState | 'failed' | 'unknown'

export interface PromptDelivery {
  readonly state: PendingPromptState
  /** Failure detail, shown after `failed:`. Null for every other state. */
  readonly message: string | null
}

/** A desktop prompt that history does not show yet. */
export interface PendingUserChatEntry {
  readonly kind: 'pending-user'
  /** `pending:<clientMessageId>`. Stable until the matching `user_message` replaces the entry. */
  readonly key: string
  /** Equals the channel row id, and the `channelMessageId` of the `user_message` that replaces this entry. */
  readonly clientMessageId: string
  readonly text: string
  readonly delivery: PromptDelivery
}

export interface UserChatEntry {
  readonly kind: 'user'
  /** Stable key for the view. Derived from the `user_message` event id. */
  readonly key: string
  readonly text: string
  readonly channelMessageId: string | null
  /** Set only when this bubble replaced a pending prompt. It keeps the last known state (A8). */
  readonly delivery: PromptDelivery | null
}

export interface AddPendingPromptInput {
  readonly clientMessageId: string
  readonly text: string
  /** Defaults to `sending`. */
  readonly state?: PendingPromptState
}

export interface UpdatePendingPromptInput {
  readonly clientMessageId: string
  readonly state: PendingPromptState
  /** Failure detail for the `failed` state. */
  readonly message?: string | null
}

export type ChatTurnState = 'open' | 'completed' | 'failed' | 'aborted'

export interface AssistantChatTurn {
  readonly kind: 'assistant'
  readonly key: string
  /** Null only for events the helper did not attach to a turn. */
  readonly turnId: string | null
  /** `open` until a terminal run event (`run_completed`, `run_failed`, `run_aborted`) arrives. */
  readonly state: ChatTurnState
  readonly failureMessage: string | null
  /** Blocks in the order they first appeared in history. */
  readonly blocks: readonly ChatBlock[]
}

export type ChatBlock = ThinkingChatBlock | AnswerChatBlock | ToolChatRow

export interface ThinkingChatBlock {
  readonly kind: 'thinking'
  readonly key: string
  readonly text: string
}

export interface AnswerChatBlock {
  readonly kind: 'answer'
  readonly key: string
  /** Outer ReAct iteration. One answer text exists per (turn, iteration). */
  readonly iteration: number
  readonly text: string
}

export type ToolRowState = 'running' | 'done' | 'failed'

export interface ToolChatRow {
  readonly kind: 'tool'
  readonly key: string
  readonly toolCallId: string
  readonly toolName: string
  readonly inputPreview: string | null
  /** Latest full snapshot of the output, or the final output once the result arrives. */
  readonly output: string | null
  readonly errorMessage: string | null
  readonly state: ToolRowState
  /** The whole edit or write of an `edit`/`write` call (114.a.2); null for other tools or when the helper sent none. */
  readonly fileChange: ToolFileChange | null
}

const UNSCOPED_TURN_ID: string = '(no turn)'
const UNKNOWN_TOOL_CALL_ID: string = '(no tool call)'

export class ChatTranscript {
  private entryList: ChatEntry[] = []
  private readonly turnIndexByKey: Map<string, number> = new Map()
  private readonly appliedEventIds: Set<string> = new Set()
  private readonly questionKeyByTurnId: Map<string, string> = new Map()
  private lastAppliedSequenceValue: number = 0
  /** Prompts that history replaced while their outcome was open. Handed out once by the call that found them. */
  private readonly replacedOpenPromptIds: string[] = []
  /** Entry keys `/clear` hid. A reload (`reset`) forgets them, so the whole history shows again. */
  private readonly hiddenEntryKeys: Set<string> = new Set()
  private clearCount: number = 0
  /** Drafts that slash commands asked to put back, by the id of the command's prompt. */
  private readonly restoreDraftByMessageId: Map<string, string> = new Map()
  /** Drafts for commands this window sent, waiting for the app to put them in the composer. */
  private readonly draftRestorations: string[] = []
  /** Settings lines added since the last {@link takeSettingsLines}. */
  private readonly newSettingsLines: SettingsLineChatEntry[] = []
  /** 114.a.6: the file each `edit`/`write` call changes, by tool call id, until its result arrives. */
  private readonly changedFilePathByToolCallId: Map<string, string> = new Map()
  /** 114.a.6: files that applied edits and writes changed since the last {@link takeChangedFilePaths}. */
  private readonly newChangedFilePaths: string[] = []

  /** Highest sequence applied (or reported by a page). The follow cursor starts here. */
  get lastAppliedSequence(): number {
    return this.lastAppliedSequenceValue
  }

  /** A snapshot of the current entries. Later events do not change a returned array. */
  entries(): readonly ChatEntry[] {
    return this.entryList.filter((entry: ChatEntry): boolean => !this.hiddenEntryKeys.has(entry.key))
  }

  /**
   * `/clear`: hides the entries shown so far and leaves a divider. View only: the stored history
   * is untouched, later events show after the divider, and `reset` (a reload) shows everything again.
   */
  clearView(): void {
    for (const entry of this.entryList) this.hiddenEntryKeys.add(entry.key)
    this.clearCount += 1
    this.entryList.push({ kind: 'cleared', key: `cleared:${this.clearCount}` })
  }

  /** Drafts that slash commands sent from this window asked to restore (for example `/queue edit 1`). Handed out once. */
  takeDraftRestorations(): string[] {
    return this.draftRestorations.splice(0)
  }

  // 114.a.6
  /**
   * Files that live `edit` and `write` results changed since the last call (the path as the agent wrote it), handed
   * out once so the editor can check its open files at once instead of at the next poll. A refused change, and the
   * events of a page loaded by {@link applyPage}, name nothing.
   */
  takeChangedFilePaths(): string[] {
    return this.newChangedFilePaths.splice(0)
  }

  /**
   * Settings lines that live events brought since the last call, handed out once so the chips can end their
   * pending state. Lines loaded by {@link applyPage} are never handed out.
   */
  takeSettingsLines(): SettingsLineChatEntry[] {
    return this.newSettingsLines.splice(0)
  }

  reset(): void {
    this.entryList = []
    this.turnIndexByKey.clear()
    this.questionKeyByTurnId.clear()
    this.appliedEventIds.clear()
    this.lastAppliedSequenceValue = 0
    this.replacedOpenPromptIds.length = 0
    this.hiddenEntryKeys.clear()
    this.clearCount = 0
    this.restoreDraftByMessageId.clear()
    this.draftRestorations.length = 0
    this.newSettingsLines.length = 0
    this.changedFilePathByToolCallId.clear()
    this.newChangedFilePaths.length = 0
  }

  /**
   * Replaces the whole transcript with one history page. Pending prompts survive the reset and go
   * after the page's entries, unless the page already holds their `user_message`.
   *
   * @returns {string[]} Client message ids of prompts the page replaced while their outcome was open.
   */
  applyPage(page: HistoryPage): string[] {
    const pendingEntries: PendingUserChatEntry[] = this.entryList.filter(
      (entry: ChatEntry): entry is PendingUserChatEntry => entry.kind === 'pending-user'
    )
    this.reset()
    this.appendEvents(page.events)
    // A page replays history. Its settings lines are not changes that just applied, and an old line
    // that happens to match a pending request must not end that request's pending state.
    this.newSettingsLines.length = 0
    this.newChangedFilePaths.length = 0
    this.lastAppliedSequenceValue = Math.max(this.lastAppliedSequenceValue, page.lastSequence)
    for (const pendingEntry of pendingEntries) this.restorePendingEntry({ pendingEntry })
    return this.takeReplacedOpenPromptIds()
  }

  /**
   * Applies events in order. Replayed events (seen sequence or event id) are ignored.
   *
   * @returns {string[]} Client message ids of prompts whose `user_message` replaced their bubble while the
   * outcome was open (`sending` or `unknown`). Their receipts are the only way to learn the outcome.
   */
  appendEvents(events: readonly HistoryEventView[]): string[] {
    for (const event of events) {
      if (!this.isNewEvent({ event })) continue
      this.recordApplied({ event })
      this.applyEvent({ event })
    }
    return this.takeReplacedOpenPromptIds()
  }

  /**
   * Shows a desktop prompt before history has it. An id the transcript already holds, pending or
   * in history, changes nothing: the send was already recorded.
   */
  addPendingPrompt({ clientMessageId, text, state = 'sending' }: AddPendingPromptInput): void {
    if (this.findPromptEntry({ clientMessageId }) !== undefined) return
    this.entryList.push({
      kind: 'pending-user',
      key: `pending:${clientMessageId}`,
      clientMessageId,
      text,
      delivery: { state, message: null }
    })
  }

  /**
   * Sets the delivery state of a prompt, whether it is still pending or history has replaced it.
   * An id the transcript does not hold is ignored.
   */
  updatePendingPrompt({ clientMessageId, state, message = null }: UpdatePendingPromptInput): void {
    const promptEntry: PendingUserChatEntry | UserChatEntry | undefined = this.findPromptEntry({ clientMessageId })
    if (promptEntry === undefined) return
    this.replaceEntry({ previous: promptEntry, next: { ...promptEntry, delivery: { state, message } } })
  }

  /** Client message ids of prompts in the `unknown` state, including bubbles that history has since replaced. */
  unknownPendingPromptIds(): string[] {
    return this.entryList.flatMap((entry: ChatEntry): string[] => {
      const clientMessageId: string | null = unknownPromptIdOf({ entry })
      return clientMessageId === null ? [] : [clientMessageId]
    })
  }

  /** A `tool_call` names the file it will change; its applied `tool_result` reports that the file changed. */
  private noteChangedFile({ event }: { readonly event: HistoryEventView }): void {
    const toolCallId: string | null = event.toolCallId
    if (toolCallId === null) return
    if (event.kind === 'tool_call' && event.toolFileChange != null) this.changedFilePathByToolCallId.set(toolCallId, event.toolFileChange.path)
    if (event.kind !== 'tool_result') return
    const path: string | undefined = this.changedFilePathByToolCallId.get(toolCallId)
    this.changedFilePathByToolCallId.delete(toolCallId)
    if (path !== undefined && !isFailedResult({ event, toolName: event.toolName ?? '' })) this.newChangedFilePaths.push(path)
  }

  private takeReplacedOpenPromptIds(): string[] {
    return this.replacedOpenPromptIds.splice(0)
  }

  private isNewEvent({ event }: { readonly event: HistoryEventView }): boolean {
    return event.sequence > this.lastAppliedSequenceValue && !this.appliedEventIds.has(event.eventId)
  }

  private recordApplied({ event }: { readonly event: HistoryEventView }): void {
    this.lastAppliedSequenceValue = event.sequence
    this.appliedEventIds.add(event.eventId)
  }

  private applyEvent({ event }: { readonly event: HistoryEventView }): void {
    switch (event.kind) {
      case 'user_message':
      case 'steering_message':
        this.appendUserEntry({ event })
        return
      case 'run_started':
        this.updateTurn({ event, update: (turn: AssistantChatTurn): AssistantChatTurn => turn })
        return
      case 'assistant_delta':
        this.updateTurn({ event, update: (turn: AssistantChatTurn): AssistantChatTurn => foldAssistantDelta({ turn, event }) })
        return
      case 'assistant_message':
        this.updateTurn({ event, update: (turn: AssistantChatTurn): AssistantChatTurn => foldAssistantMessage({ turn, event }) })
        return
      case 'tool_call':
      case 'tool_output_update':
      case 'tool_result':
        this.updateTurn({ event, update: (turn: AssistantChatTurn): AssistantChatTurn => foldToolEvent({ turn, event }) })
        this.noteChangedFile({ event })
        return
      case 'run_completed':
        this.updateTurn({
          event,
          update: (turn: AssistantChatTurn): AssistantChatTurn => closeTurn({ turn, state: 'completed', failureMessage: null })
        })
        return
      case 'run_failed':
        this.updateTurn({
          event,
          update: (turn: AssistantChatTurn): AssistantChatTurn =>
            closeTurn({ turn, state: 'failed', failureMessage: event.errorMessage })
        })
        return
      case 'run_aborted':
        this.updateTurn({
          event,
          update: (turn: AssistantChatTurn): AssistantChatTurn => closeTurn({ turn, state: 'aborted', failureMessage: null })
        })
        return
      case 'workflow_update':
        // Workflow progress is not part of the chat transcript.
        return
      case 'slash_command_started':
        this.appendCommandEntries({ event, status: 'running' })
        return
      case 'slash_command':
        this.finishOrAppendCommand({ event })
        return
      case 'session_settings_changed':
        this.appendSettingsLine({ event })
        return
      default: {
        // Compile-time check: a new DesktopEventKind must be classified above.
        const unclassifiedKind: never = event.kind
        void unclassifiedKind
        return
      }
    }
  }

  /**
   * A slash command shows as its command line (taking over a pending bubble), then its result right after it.
   * A start event gives a `running` result that the command's record later finishes in place.
   */
  private appendCommandEntries({ event, status }: { readonly event: HistoryEventView; readonly status: CommandEntryStatus }): void {
    if (event.restoreDraft !== null && event.channelMessageId !== null) {
      this.restoreDraftByMessageId.set(event.channelMessageId, event.restoreDraft)
    }
    this.appendUserEntry({ event })
    const commandKey: string = `user:${event.eventId}`
    const resultEntry: CommandResultChatEntry = {
      kind: 'command-result',
      key: `command-result:${event.eventId}`,
      text: status === 'running' ? '' : (event.resultText ?? ''),
      status,
      commandLine: event.text ?? '',
      channelMessageId: event.channelMessageId,
      startedAt: status === 'running' ? event.recordedAt : null
    }
    const commandIndex: number = this.entryList.findIndex((entry: ChatEntry): boolean => entry.key === commandKey)
    this.entryList.splice(commandIndex + 1, 0, resultEntry)
    this.moveTurnIndexesAfterInsertion({ insertedAt: commandIndex + 1 })
    if (this.hiddenEntryKeys.has(commandKey)) this.hiddenEntryKeys.add(resultEntry.key)
  }

  /** The record of a command whose start is shown finishes that entry; any other record adds its own entries. */
  private finishOrAppendCommand({ event }: { readonly event: HistoryEventView }): void {
    const runningEntry: CommandResultChatEntry | undefined = this.findRunningCommand({ channelMessageId: event.channelMessageId })
    if (runningEntry === undefined) {
      this.appendCommandEntries({ event, status: event.commandStatus ?? 'completed' })
      return
    }
    this.replaceEntry({
      previous: runningEntry,
      next: { ...runningEntry, status: event.commandStatus ?? 'completed', text: event.resultText ?? '' }
    })
    if (event.restoreDraft !== null && event.channelMessageId !== null) {
      this.restoreDraftByMessageId.set(event.channelMessageId, event.restoreDraft)
      // The start already replaced this window's pending bubble, which is when a draft is normally queued.
      const promptEntry: PendingUserChatEntry | UserChatEntry | undefined = this.findPromptEntry({ clientMessageId: event.channelMessageId })
      if (promptEntry !== undefined && promptEntry.delivery !== null) {
        this.queueDraftRestoration({ clientMessageId: event.channelMessageId })
      }
    }
  }

  private findRunningCommand({ channelMessageId }: { readonly channelMessageId: string | null }): CommandResultChatEntry | undefined {
    if (channelMessageId === null) return undefined
    return this.entryList.find(
      (entry: ChatEntry): entry is CommandResultChatEntry =>
        entry.kind === 'command-result' && entry.status === 'running' && entry.channelMessageId === channelMessageId
    )
  }

  private appendSettingsLine({ event }: { readonly event: HistoryEventView }): void {
    const line: SettingsLineChatEntry = {
      kind: 'settings-line',
      key: `settings-line:${event.eventId}`,
      previousModelName: event.previousModelName,
      previousReasoningLevel: event.previousReasoningLevel,
      modelName: event.modelName,
      reasoningLevel: event.reasoningLevel
    }
    this.entryList.push(line)
    this.newSettingsLines.push(line)
  }

  /** Queues the draft a command asked to restore, once, for the window that sent the command. */
  private queueDraftRestoration({ clientMessageId }: { readonly clientMessageId: string | null }): void {
    if (clientMessageId === null) return
    const draft: string | undefined = this.restoreDraftByMessageId.get(clientMessageId)
    if (draft === undefined) return
    this.restoreDraftByMessageId.delete(clientMessageId)
    this.draftRestorations.push(draft)
  }

  /** A `user_message` that answers a pending prompt takes its position and its delivery state. */
  private appendUserEntry({ event }: { readonly event: HistoryEventView }): void {
    const pendingEntry: PendingUserChatEntry | undefined = this.findPendingEntry({
      clientMessageId: event.channelMessageId
    })
    const userEntry: UserChatEntry = {
      kind: 'user',
      key: `user:${event.eventId}`,
      text: event.text ?? '',
      channelMessageId: event.channelMessageId,
      delivery: pendingEntry?.delivery ?? null
    }
    if (event.kind === 'user_message' && event.turnId !== null) {
      this.questionKeyByTurnId.set(event.turnId, userEntry.key)
    }
    if (pendingEntry !== undefined) {
      this.replaceEntry({ previous: pendingEntry, next: userEntry })
      this.recordReplacedOpenPrompt({ clientMessageId: pendingEntry.clientMessageId, delivery: pendingEntry.delivery })
      this.queueDraftRestoration({ clientMessageId: pendingEntry.clientMessageId })
      if (event.kind === 'user_message') this.placeTurnAfterQuestion({ turnId: event.turnId })
      return
    }
    this.insertUserEntryBeforeTurn({ userEntry, turnId: event.kind === 'user_message' ? event.turnId : null })
  }

  /** Inserts a persisted question immediately before its matching response, if that response is already present. */
  private insertUserEntryBeforeTurn({ userEntry, turnId }: { readonly userEntry: UserChatEntry; readonly turnId: string | null }): void {
    if (turnId === null) {
      this.entryList.push(userEntry)
      return
    }
    const assistantTurnIndex: number | undefined = this.turnIndexByKey.get(turnKeyOf({ turnId }))
    if (assistantTurnIndex === undefined) {
      this.entryList.push(userEntry)
      return
    }
    this.entryList.splice(assistantTurnIndex, 0, userEntry)
    this.moveTurnIndexesAfterInsertion({ insertedAt: assistantTurnIndex })
  }

  /** Moves only an identified response, leaving optimistic questions in their submission order. */
  private placeTurnAfterQuestion({ turnId }: { readonly turnId: string | null }): void {
    if (turnId === null) return
    const questionKey: string | undefined = this.questionKeyByTurnId.get(turnId)
    const turnIndex: number | undefined = this.turnIndexByKey.get(turnKeyOf({ turnId }))
    if (questionKey === undefined || turnIndex === undefined) return
    const questionIndex: number = this.entryList.findIndex((entry: ChatEntry): boolean => entry.key === questionKey)
    if (questionIndex < 0 || turnIndex === questionIndex + 1) return
    const [turn]: ChatEntry[] = this.entryList.splice(turnIndex, 1)
    this.entryList.splice(questionIndex + (turnIndex < questionIndex ? 0 : 1), 0, turn)
    this.entryList.forEach((entry: ChatEntry, index: number): void => {
      if (entry.kind === 'assistant') this.turnIndexByKey.set(entry.key, index)
    })
  }

  /** Keeps every stored assistant index aligned after inserting its question before it. */
  private moveTurnIndexesAfterInsertion({ insertedAt }: { readonly insertedAt: number }): void {
    for (const [turnKey, turnIndex] of this.turnIndexByKey.entries()) {
      if (turnIndex >= insertedAt) this.turnIndexByKey.set(turnKey, turnIndex + 1)
    }
  }

  /** Puts a pending prompt back after a page reset. If the page holds its `user_message`, that bubble adopts the state. */
  private restorePendingEntry({ pendingEntry }: { readonly pendingEntry: PendingUserChatEntry }): void {
    const historyEntry: UserChatEntry | undefined = this.entryList.find(
      (entry: ChatEntry): entry is UserChatEntry =>
        entry.kind === 'user' && entry.channelMessageId === pendingEntry.clientMessageId
    )
    if (historyEntry === undefined) {
      this.entryList.push(pendingEntry)
      return
    }
    this.replaceEntry({ previous: historyEntry, next: { ...historyEntry, delivery: pendingEntry.delivery } })
    this.recordReplacedOpenPrompt({ clientMessageId: pendingEntry.clientMessageId, delivery: pendingEntry.delivery })
    this.queueDraftRestoration({ clientMessageId: pendingEntry.clientMessageId })
  }

  /** Keeps a replaced prompt whose outcome is still open, so the caller can ask the helper for its receipt. */
  private recordReplacedOpenPrompt({
    clientMessageId,
    delivery
  }: {
    readonly clientMessageId: string
    readonly delivery: PromptDelivery
  }): void {
    if (isOutcomeOpen({ state: delivery.state })) this.replacedOpenPromptIds.push(clientMessageId)
  }

  private findPendingEntry({ clientMessageId }: { readonly clientMessageId: string | null }): PendingUserChatEntry | undefined {
    if (clientMessageId === null) return undefined
    return this.entryList.find(
      (entry: ChatEntry): entry is PendingUserChatEntry => entry.kind === 'pending-user' && entry.clientMessageId === clientMessageId
    )
  }

  /** The bubble for a desktop prompt id: its pending entry, or the user bubble history made of it. */
  private findPromptEntry({ clientMessageId }: { readonly clientMessageId: string }): PendingUserChatEntry | UserChatEntry | undefined {
    for (const entry of this.entryList) {
      if (entry.kind === 'pending-user' && entry.clientMessageId === clientMessageId) return entry
      if (entry.kind === 'user' && entry.channelMessageId === clientMessageId) return entry
    }
    return undefined
  }

  /** Swaps one entry for another in the same slot. Turn indexes stay valid because the list never shifts. */
  private replaceEntry({ previous, next }: { readonly previous: ChatEntry; readonly next: ChatEntry }): void {
    this.entryList[this.entryList.indexOf(previous)] = next
    if (this.hiddenEntryKeys.has(previous.key)) this.hiddenEntryKeys.add(next.key)
  }

  /** Finds the event's turn, creating it as `open` the first time it is seen, then applies `update`. */
  private updateTurn({
    event,
    update
  }: {
    readonly event: HistoryEventView
    readonly update: (turn: AssistantChatTurn) => AssistantChatTurn
  }): void {
    const turnKey: string = turnKeyOf({ turnId: event.turnId })
    const existingIndex: number | undefined = this.turnIndexByKey.get(turnKey)
    if (existingIndex === undefined) {
      this.entryList.push(update(createOpenTurn({ key: turnKey, turnId: event.turnId })))
      this.turnIndexByKey.set(turnKey, this.entryList.length - 1)
      this.placeTurnAfterQuestion({ turnId: event.turnId })
      return
    }
    this.entryList[existingIndex] = update(this.assistantTurnAt({ index: existingIndex }))
  }

  private assistantTurnAt({ index }: { readonly index: number }): AssistantChatTurn {
    const entry: ChatEntry | undefined = this.entryList[index]
    if (entry?.kind !== 'assistant') throw new Error('Turn index points at a non-turn entry')
    return entry
  }
}

interface TurnEventInput {
  readonly turn: AssistantChatTurn
  readonly event: HistoryEventView
}

/** A prompt whose outcome is still open: the send has not answered (`sending`) or its outcome is unknown. */
function isOutcomeOpen({ state }: { readonly state: PendingPromptState }): boolean {
  return state === 'sending' || state === 'unknown'
}

/** The client message id of a prompt bubble that is in the `unknown` state, or null for any other entry. */
function unknownPromptIdOf({ entry }: { readonly entry: ChatEntry }): string | null {
  switch (entry.kind) {
    case 'pending-user':
      return entry.delivery.state === 'unknown' ? entry.clientMessageId : null
    case 'user':
      return entry.delivery?.state === 'unknown' ? entry.channelMessageId : null
    case 'assistant':
    case 'command-result':
    case 'settings-line':
    case 'cleared':
      return null
  }
}

function turnKeyOf({ turnId }: { readonly turnId: string | null }): string {
  return `turn:${turnId ?? UNSCOPED_TURN_ID}`
}

/** Block identity inside a turn: the stored `block_id`, or the iteration when the event has none. */
function blockKeyOf({ event }: { readonly event: HistoryEventView }): string {
  return event.blockId ?? `iteration-${event.iteration}`
}

function createOpenTurn({ key, turnId }: { readonly key: string; readonly turnId: string | null }): AssistantChatTurn {
  return { kind: 'assistant', key, turnId, state: 'open', failureMessage: null, blocks: [] }
}

function closeTurn({
  turn,
  state,
  failureMessage
}: {
  readonly turn: AssistantChatTurn
  readonly state: Exclude<ChatTurnState, 'open'>
  readonly failureMessage: string | null
}): AssistantChatTurn {
  return { ...turn, state, failureMessage }
}

/** Replaces the block with the same key, or appends it when the turn does not have it yet. */
function putBlock({ turn, block }: { readonly turn: AssistantChatTurn; readonly block: ChatBlock }): AssistantChatTurn {
  const exists: boolean = turn.blocks.some((existing: ChatBlock): boolean => existing.key === block.key)
  const blocks: ChatBlock[] = exists
    ? turn.blocks.map((existing: ChatBlock): ChatBlock => (existing.key === block.key ? block : existing))
    : [...turn.blocks, block]
  return { ...turn, blocks }
}

function foldAssistantDelta(input: TurnEventInput): AssistantChatTurn {
  const deltaKind: string = input.event.deltaKind ?? ''
  return isThinkingDeltaKind({ deltaKind })
    ? foldThinkingDelta({ ...input, deltaKind })
    : foldAnswerDelta({ ...input, deltaKind })
}

/**
 * §5.6 rule 3: a `delta_kind` containing `thinking` or `reasoning` is a thinking block; any
 * other delta is answer text. Keep this substring rule so it matches the stored kinds above.
 */
function isThinkingDeltaKind({ deltaKind }: { readonly deltaKind: string }): boolean {
  return deltaKind.includes('thinking') || deltaKind.includes('reasoning')
}

/**
 * How one delta changes block text. `*_start` has no text, `*_delta` adds a chunk, and `*_end`
 * carries the final text, which replaces what was streamed (so a repaired thinking block is
 * not doubled).
 */
function nextDeltaText({
  currentText,
  event,
  deltaKind
}: {
  readonly currentText: string
  readonly event: HistoryEventView
  readonly deltaKind: string
}): string {
  if (event.text === null) return currentText
  if (deltaKind.endsWith('_end')) return event.text
  return currentText + event.text
}

function foldThinkingDelta({ turn, event, deltaKind }: TurnEventInput & { readonly deltaKind: string }): AssistantChatTurn {
  const key: string = `thinking:${blockKeyOf({ event })}`
  const existing: ThinkingChatBlock | undefined = turn.blocks.find(
    (block: ChatBlock): block is ThinkingChatBlock => block.kind === 'thinking' && block.key === key
  )
  const block: ThinkingChatBlock = {
    kind: 'thinking',
    key,
    text: nextDeltaText({ currentText: existing?.text ?? '', event, deltaKind })
  }
  return putBlock({ turn, block })
}

function foldAnswerDelta({ turn, event, deltaKind }: TurnEventInput & { readonly deltaKind: string }): AssistantChatTurn {
  const key: string = `answer:${blockKeyOf({ event })}`
  const existing: AnswerChatBlock | undefined = turn.blocks.find(
    (block: ChatBlock): block is AnswerChatBlock => block.kind === 'answer' && block.key === key
  )
  const block: AnswerChatBlock = {
    kind: 'answer',
    key,
    iteration: event.iteration,
    text: nextDeltaText({ currentText: existing?.text ?? '', event, deltaKind })
  }
  return putBlock({ turn, block })
}

/**
 * `assistant_message` is the complete answer of one iteration. It replaces the streamed answer
 * text for that (turn, iteration) instead of adding to it, so the text is never shown twice.
 * An empty message never erases streamed text.
 */
function foldAssistantMessage({ turn, event }: TurnEventInput): AssistantChatTurn {
  const finalText: string = event.text ?? ''
  if (finalText === '') return turn

  const iteration: number = event.iteration
  const isAnswerOfIteration = (block: ChatBlock): block is AnswerChatBlock =>
    block.kind === 'answer' && block.iteration === iteration
  const answersOfIteration: AnswerChatBlock[] = turn.blocks.filter(isAnswerOfIteration)
  if (answersOfIteration.length === 0) {
    return putBlock({
      turn,
      block: { kind: 'answer', key: `answer:${blockKeyOf({ event })}`, iteration, text: finalText }
    })
  }

  const keptKey: string = answersOfIteration[0].key
  const blocks: ChatBlock[] = turn.blocks.flatMap((block: ChatBlock): ChatBlock[] => {
    if (!isAnswerOfIteration(block)) return [block]
    if (block.key !== keptKey) return []
    return [{ ...block, text: finalText }]
  })
  return { ...turn, blocks }
}

/**
 * Tool rows are keyed by `tool_call_id`. `tool_call` sets the input preview and the file change. `tool_output_update`
 * replaces the output with its snapshot. `tool_result` sets the final output and whether it failed.
 */
function foldToolEvent({ turn, event }: TurnEventInput): AssistantChatTurn {
  const toolCallId: string = event.toolCallId ?? UNKNOWN_TOOL_CALL_ID
  const key: string = `tool:${toolCallId}`
  const existing: ToolChatRow | undefined = turn.blocks.find(
    (block: ChatBlock): block is ToolChatRow => block.kind === 'tool' && block.key === key
  )
  const row: ToolChatRow = existing ?? createToolRow({ key, toolCallId, toolName: event.toolName ?? 'tool' })
  return putBlock({ turn, block: applyToolEvent({ row, event }) })
}

function createToolRow({
  key,
  toolCallId,
  toolName
}: {
  readonly key: string
  readonly toolCallId: string
  readonly toolName: string
}): ToolChatRow {
  return {
    kind: 'tool',
    key,
    toolCallId,
    toolName,
    inputPreview: null,
    output: null,
    errorMessage: null,
    state: 'running',
    fileChange: null
  }
}

/** Tools whose refusal is returned as text starting with `Error`, not raised (`edit.py`, `write.py`). */
const FILE_CHANGE_TOOL_NAMES: ReadonlySet<string> = new Set<string>(['edit', 'write'])

/**
 * A result failed when it carries an error message, or, for `edit`/`write`, when its output starts with `Error`:
 * those tools report a refused change as their output and leave the error message empty (114 §4.6).
 */
function isFailedResult({ event, toolName }: { readonly event: HistoryEventView; readonly toolName: string }): boolean {
  if (event.errorMessage !== null) return true
  return FILE_CHANGE_TOOL_NAMES.has(toolName) && (event.toolOutput ?? '').startsWith('Error')
}

function applyToolEvent({ row, event }: { readonly row: ToolChatRow; readonly event: HistoryEventView }): ToolChatRow {
  switch (event.kind) {
    case 'tool_call':
      return {
        ...row,
        toolName: event.toolName ?? row.toolName,
        inputPreview: event.toolInputPreview ?? row.inputPreview,
        fileChange: event.toolFileChange ?? row.fileChange
      }
    case 'tool_output_update':
      return { ...row, output: event.text ?? row.output }
    case 'tool_result':
      return {
        ...row,
        toolName: event.toolName ?? row.toolName,
        output: event.toolOutput ?? row.output,
        errorMessage: event.errorMessage,
        state: isFailedResult({ event, toolName: event.toolName ?? row.toolName }) ? 'failed' : 'done'
      }
    default:
      return row
  }
}
