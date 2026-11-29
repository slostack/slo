import type { HistoryEventView, HistoryPage, PromptReceiptState } from '../../../shared/contract'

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

export type ChatEntry = UserChatEntry | PendingUserChatEntry | AssistantChatTurn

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

  /** Highest sequence applied (or reported by a page). The follow cursor starts here. */
  get lastAppliedSequence(): number {
    return this.lastAppliedSequenceValue
  }

  /** A snapshot of the current entries. Later events do not change a returned array. */
  entries(): readonly ChatEntry[] {
    return [...this.entryList]
  }

  reset(): void {
    this.entryList = []
    this.turnIndexByKey.clear()
    this.questionKeyByTurnId.clear()
    this.appliedEventIds.clear()
    this.lastAppliedSequenceValue = 0
    this.replacedOpenPromptIds.length = 0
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
      default: {
        // Compile-time check: a new DesktopEventKind must be classified above.
        const unclassifiedKind: never = event.kind
        void unclassifiedKind
        return
      }
    }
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
 * Tool rows are keyed by `tool_call_id`. `tool_output_update` replaces the output with its
 * snapshot. `tool_result` sets the final output, and it is `failed` when it has an error message.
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
    state: 'running'
  }
}

function applyToolEvent({ row, event }: { readonly row: ToolChatRow; readonly event: HistoryEventView }): ToolChatRow {
  switch (event.kind) {
    case 'tool_call':
      return {
        ...row,
        toolName: event.toolName ?? row.toolName,
        inputPreview: event.toolInputPreview ?? row.inputPreview
      }
    case 'tool_output_update':
      return { ...row, output: event.text ?? row.output }
    case 'tool_result':
      return {
        ...row,
        toolName: event.toolName ?? row.toolName,
        output: event.toolOutput ?? row.output,
        errorMessage: event.errorMessage,
        state: event.errorMessage === null ? 'done' : 'failed'
      }
    default:
      return row
  }
}
