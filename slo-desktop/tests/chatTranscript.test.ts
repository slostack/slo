// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'
import type { HistoryEventView, HistoryPage } from '../src/shared/contract'
import {
  ChatTranscript,
  type AssistantChatTurn,
  type ChatBlock,
  type ChatEntry,
  type ToolChatRow
} from '../src/renderer/src/chat/chatTranscript'

const SESSION_ID: string = '3f9a1c2e-7b1d-4c2a-9e51-0a1b2c3d4e5f'

/** Builds one history event with every optional field empty, as the helper projects it. */
function historyEvent(input: Pick<HistoryEventView, 'sequence' | 'kind'> & Partial<HistoryEventView>): HistoryEventView {
  return {
    eventId: `event-${input.sequence}`,
    turnId: 'turn-1',
    iteration: 1,
    recordedAt: '2026-11-28T10:00:00Z',
    text: null,
    deltaKind: null,
    blockId: null,
    toolName: null,
    toolCallId: null,
    toolInputPreview: null,
    toolOutput: null,
    errorMessage: null,
    channelMessageId: null,
    ...input
  }
}

function historyPage(input: { events: HistoryEventView[]; lastSequence: number }): HistoryPage {
  return { sessionId: SESSION_ID, events: input.events, lastSequence: input.lastSequence, revision: 'rev-1', earlierOmitted: false }
}

function onlyTurn(entries: readonly ChatEntry[]): AssistantChatTurn {
  const turns: AssistantChatTurn[] = entries.filter((entry): entry is AssistantChatTurn => entry.kind === 'assistant')
  expect(turns).toHaveLength(1)
  return turns[0]
}

function answerTexts(turn: AssistantChatTurn): string[] {
  return turn.blocks.flatMap((block: ChatBlock) => (block.kind === 'answer' ? [block.text] : []))
}

function toolRows(turn: AssistantChatTurn): ToolChatRow[] {
  return turn.blocks.flatMap((block: ChatBlock) => (block.kind === 'tool' ? [block] : []))
}

describe('ChatTranscript fold (113.a.2.1 §5.6, A9)', () => {
  it('places a lifecycle-first assistant turn after its matching user question', () => {
    const transcript: ChatTranscript = new ChatTranscript()

    transcript.appendEvents([
      historyEvent({ sequence: 1, kind: 'run_started', turnId: 'turn-1' }),
      historyEvent({ sequence: 2, kind: 'assistant_delta', turnId: 'turn-1', deltaKind: 'text_delta', blockId: 'text:1:0', text: 'Answer' }),
      historyEvent({ sequence: 3, kind: 'user_message', turnId: 'turn-1', text: 'Question', channelMessageId: CLIENT_MESSAGE_ID })
    ])

    expect(transcript.entries()).toEqual([
      expect.objectContaining({ kind: 'user', text: 'Question', channelMessageId: CLIENT_MESSAGE_ID }),
      expect.objectContaining({ kind: 'assistant', turnId: 'turn-1' })
    ])
  })

  it.each(['lifecycle-first', 'question-first'] as const)('converges queued optimistic prompts with replay when events are %s', (order) => {
    const live: ChatTranscript = new ChatTranscript()
    live.addPendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, text: 'First' })
    live.addPendingPrompt({ clientMessageId: OTHER_CLIENT_MESSAGE_ID, text: 'Second' })
    const kinds: HistoryEventView['kind'][] = order === 'lifecycle-first'
      ? ['run_started', 'user_message'] : ['user_message', 'run_started']
    const events: HistoryEventView[] = [
      ...kinds.map((kind, index): HistoryEventView => historyEvent({
        sequence: index + 1, kind, turnId: 'first', text: kind === 'user_message' ? 'First' : null,
        channelMessageId: kind === 'user_message' ? CLIENT_MESSAGE_ID : null
      })),
      historyEvent({ sequence: 3, kind: 'assistant_message', turnId: 'first', text: 'First answer' }),
      historyEvent({ sequence: 4, kind: 'run_completed', turnId: 'first' }),
      historyEvent({ sequence: 5, kind: 'run_started', turnId: 'second' }),
      historyEvent({ sequence: 6, kind: 'user_message', turnId: 'second', text: 'Second', channelMessageId: OTHER_CLIENT_MESSAGE_ID }),
      historyEvent({ sequence: 7, kind: 'assistant_message', turnId: 'second', text: 'Second answer' }),
      historyEvent({ sequence: 8, kind: 'run_failed', turnId: 'second', errorMessage: 'failed' })
    ]
    for (const event of events) live.appendEvents([event])
    const replay: ChatTranscript = new ChatTranscript()
    replay.applyPage(historyPage({ events, lastSequence: 8 }))
    expect(live.entries().map((entry): string => entry.key)).toEqual(replay.entries().map((entry): string => entry.key))
    expect(live.entries().map((entry): string => entry.kind)).toEqual(['user', 'assistant', 'user', 'assistant'])
    const turns: AssistantChatTurn[] = live.entries().filter((entry): entry is AssistantChatTurn => entry.kind === 'assistant')
    expect(turns.map(answerTexts)).toEqual([['First answer'], ['Second answer']])
    expect(turns.map((turn): string => turn.state)).toEqual(['completed', 'failed'])
  })

  it('moves a response behind a late optimistic question and keeps later streaming on that response', () => {
    const transcript: ChatTranscript = new ChatTranscript()
    transcript.appendEvents([historyEvent({ sequence: 1, kind: 'run_started' })])
    transcript.addPendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, text: 'Question' })
    expect(transcript.appendEvents([
      historyEvent({ sequence: 2, kind: 'user_message', text: 'Question', channelMessageId: CLIENT_MESSAGE_ID }),
      historyEvent({ sequence: 3, kind: 'assistant_message', text: 'Answer' })
    ])).toEqual([CLIENT_MESSAGE_ID])
    expect(transcript.entries().map((entry: ChatEntry): string => entry.kind)).toEqual(['user', 'assistant'])
    expect(answerTexts(onlyTurn(transcript.entries()))).toEqual(['Answer'])
  })

  it('does not attach an unidentified question to a neighboring response', () => {
    const transcript: ChatTranscript = new ChatTranscript()
    transcript.appendEvents([
      historyEvent({ sequence: 1, kind: 'run_started', turnId: null }),
      historyEvent({ sequence: 2, kind: 'user_message', turnId: null, text: 'Unidentified' })
    ])
    expect(transcript.entries().map((entry: ChatEntry): string => entry.kind)).toEqual(['assistant', 'user'])
  })

  it('keeps steering after the response it steers instead of treating it as the originating question', () => {
    const transcript: ChatTranscript = new ChatTranscript()
    transcript.appendEvents([
      historyEvent({ sequence: 1, kind: 'run_started' }),
      historyEvent({ sequence: 2, kind: 'user_message', text: 'Question' }),
      historyEvent({ sequence: 3, kind: 'assistant_message', text: 'Answer' }),
      historyEvent({ sequence: 4, kind: 'steering_message', text: 'Change direction' }),
      historyEvent({ sequence: 5, kind: 'run_aborted' })
    ])
    expect(transcript.entries()).toEqual([
      expect.objectContaining({ kind: 'user', text: 'Question' }),
      expect.objectContaining({ kind: 'assistant', state: 'aborted' }),
      expect.objectContaining({ kind: 'user', text: 'Change direction' })
    ])
  })

  it('shows one answer text when assistant deltas are followed by assistant_message', () => {
    const transcript: ChatTranscript = new ChatTranscript()

    transcript.appendEvents([
      historyEvent({ sequence: 1, kind: 'user_message', turnId: null, text: 'Say hello' }),
      historyEvent({ sequence: 2, kind: 'run_started' }),
      historyEvent({ sequence: 3, kind: 'assistant_delta', deltaKind: 'text_start', blockId: 'text:1:0' }),
      historyEvent({ sequence: 4, kind: 'assistant_delta', deltaKind: 'text_delta', blockId: 'text:1:0', text: 'Hel' }),
      historyEvent({ sequence: 5, kind: 'assistant_delta', deltaKind: 'text_delta', blockId: 'text:1:0', text: 'lo' }),
      historyEvent({ sequence: 6, kind: 'assistant_message', text: 'Hello' }),
      historyEvent({ sequence: 7, kind: 'run_completed', text: 'Hello' })
    ])

    expect(answerTexts(onlyTurn(transcript.entries()))).toEqual(['Hello'])
  })

  it('replaces streamed answer text with the text_end content when the block closes', () => {
    const transcript: ChatTranscript = new ChatTranscript()

    transcript.appendEvents([
      historyEvent({ sequence: 1, kind: 'assistant_delta', deltaKind: 'text_delta', blockId: 'text:1:0', text: 'Hel' }),
      historyEvent({ sequence: 2, kind: 'assistant_delta', deltaKind: 'text_delta', blockId: 'text:1:0', text: 'lo' }),
      historyEvent({ sequence: 3, kind: 'assistant_delta', deltaKind: 'text_end', blockId: 'text:1:0', text: 'Hello' })
    ])

    expect(answerTexts(onlyTurn(transcript.entries()))).toEqual(['Hello'])
  })

  it('routes thinking deltas to a thinking block and keeps them out of the answer', () => {
    const transcript: ChatTranscript = new ChatTranscript()

    transcript.appendEvents([
      historyEvent({ sequence: 1, kind: 'assistant_delta', deltaKind: 'thinking_start', blockId: 'thinking:1:0' }),
      historyEvent({ sequence: 2, kind: 'assistant_delta', deltaKind: 'thinking_delta', blockId: 'thinking:1:0', text: 'Pondering' }),
      historyEvent({ sequence: 3, kind: 'assistant_delta', deltaKind: 'thinking_end', blockId: 'thinking:1:0' }),
      historyEvent({ sequence: 4, kind: 'assistant_delta', deltaKind: 'text_delta', blockId: 'text:1:0', text: 'Answer' })
    ])

    const turn: AssistantChatTurn = onlyTurn(transcript.entries())
    expect(turn.blocks.map((block: ChatBlock) => block.kind)).toEqual(['thinking', 'answer'])
    expect(turn.blocks[0]).toMatchObject({ kind: 'thinking', text: 'Pondering' })
    expect(answerTexts(turn)).toEqual(['Answer'])
  })

  it('ignores replayed events so the transcript has no duplicate entries or text', () => {
    const replayedEvents: HistoryEventView[] = [
      historyEvent({ sequence: 1, kind: 'user_message', turnId: null, text: 'Hi' }),
      historyEvent({ sequence: 2, kind: 'assistant_delta', deltaKind: 'text_delta', blockId: 'text:1:0', text: 'Hey' }),
      historyEvent({ sequence: 3, kind: 'assistant_message', text: 'Hey' }),
      historyEvent({ sequence: 4, kind: 'run_completed', text: 'Hey' })
    ]
    const transcript: ChatTranscript = new ChatTranscript()
    transcript.applyPage(historyPage({ events: replayedEvents, lastSequence: 4 }))
    const entriesBeforeReplay: readonly ChatEntry[] = transcript.entries()

    transcript.appendEvents(replayedEvents)
    transcript.appendEvents([historyEvent({ sequence: 99, eventId: 'event-1', kind: 'user_message', turnId: null, text: 'Hi again' })])

    expect(transcript.entries()).toEqual(entriesBeforeReplay)
    expect(transcript.lastAppliedSequence).toBe(4)
  })

  it('marks a tool row done when its result carries no error message', () => {
    const transcript: ChatTranscript = new ChatTranscript()

    transcript.appendEvents([
      historyEvent({
        sequence: 1,
        kind: 'tool_call',
        toolCallId: 'call-1',
        toolName: 'bash',
        toolInputPreview: '{"command":"ls"}'
      }),
      historyEvent({ sequence: 2, kind: 'tool_output_update', toolCallId: 'call-1', toolName: 'bash', text: 'a.txt' }),
      historyEvent({ sequence: 3, kind: 'tool_result', toolCallId: 'call-1', toolName: 'bash', toolOutput: 'a.txt\nb.txt' })
    ])

    const [row]: ToolChatRow[] = toolRows(onlyTurn(transcript.entries()))
    expect(row).toMatchObject({
      toolCallId: 'call-1',
      toolName: 'bash',
      inputPreview: '{"command":"ls"}',
      output: 'a.txt\nb.txt',
      state: 'done',
      errorMessage: null
    })
  })

  it('marks a tool row failed when its result carries an error message', () => {
    const transcript: ChatTranscript = new ChatTranscript()

    transcript.appendEvents([
      historyEvent({ sequence: 1, kind: 'tool_call', toolCallId: 'call-2', toolName: 'bash' }),
      historyEvent({ sequence: 2, kind: 'tool_result', toolCallId: 'call-2', toolName: 'bash', toolOutput: 'boom', errorMessage: 'exit 1' })
    ])

    const [row]: ToolChatRow[] = toolRows(onlyTurn(transcript.entries()))
    expect(row).toMatchObject({ state: 'failed', errorMessage: 'exit 1', output: 'boom' })
  })

  it('replaces tool output with each snapshot because tool_output_update carries the whole output so far', () => {
    const transcript: ChatTranscript = new ChatTranscript()

    transcript.appendEvents([
      historyEvent({ sequence: 1, kind: 'tool_call', toolCallId: 'call-3', toolName: 'bash' }),
      historyEvent({ sequence: 2, kind: 'tool_output_update', toolCallId: 'call-3', toolName: 'bash', text: 'line 1' }),
      historyEvent({ sequence: 3, kind: 'tool_output_update', toolCallId: 'call-3', toolName: 'bash', text: 'line 1\nline 2' })
    ])

    const [row]: ToolChatRow[] = toolRows(onlyTurn(transcript.entries()))
    expect(row).toMatchObject({ state: 'running', output: 'line 1\nline 2' })
  })

  it.each([
    { terminalKind: 'run_completed' as const, expectedState: 'completed' },
    { terminalKind: 'run_failed' as const, expectedState: 'failed' },
    { terminalKind: 'run_aborted' as const, expectedState: 'aborted' }
  ])('closes the turn as $expectedState when $terminalKind arrives', ({ terminalKind, expectedState }) => {
    const transcript: ChatTranscript = new ChatTranscript()

    transcript.appendEvents([
      historyEvent({ sequence: 1, kind: 'run_started' }),
      historyEvent({ sequence: 2, kind: 'assistant_delta', deltaKind: 'text_delta', blockId: 'text:1:0', text: 'Working' }),
      historyEvent({ sequence: 3, kind: terminalKind })
    ])

    expect(onlyTurn(transcript.entries()).state).toBe(expectedState)
  })

  it('keeps the run_failed error message on the turn when the run fails', () => {
    const transcript: ChatTranscript = new ChatTranscript()

    transcript.appendEvents([
      historyEvent({ sequence: 1, kind: 'run_started' }),
      historyEvent({ sequence: 2, kind: 'run_failed', errorMessage: 'provider timeout' })
    ])

    expect(onlyTurn(transcript.entries())).toMatchObject({ state: 'failed', failureMessage: 'provider timeout' })
  })

  it('keeps the channel message id on user entries for the later pending-prompt reconciliation', () => {
    const transcript: ChatTranscript = new ChatTranscript()

    transcript.appendEvents([
      historyEvent({ sequence: 1, kind: 'user_message', turnId: null, text: 'Hi', channelMessageId: 'msg-1' })
    ])

    expect(transcript.entries()).toEqual([
      expect.objectContaining({ kind: 'user', text: 'Hi', channelMessageId: 'msg-1' })
    ])
  })

  it('discards the previous entries when applyPage is called again', () => {
    const transcript: ChatTranscript = new ChatTranscript()
    transcript.applyPage(
      historyPage({
        events: [historyEvent({ sequence: 1, kind: 'user_message', turnId: null, text: 'first session message' })],
        lastSequence: 1
      })
    )

    transcript.applyPage(
      historyPage({
        events: [historyEvent({ sequence: 5, eventId: 'event-5', kind: 'user_message', turnId: null, text: 'second page' })],
        lastSequence: 7
      })
    )

    expect(transcript.entries()).toEqual([expect.objectContaining({ kind: 'user', text: 'second page' })])
    expect(transcript.lastAppliedSequence).toBe(7)
  })
})

const CLIENT_MESSAGE_ID: string = '0b6f7c2e-5d1a-4e8b-9c3f-2a1b0c9d8e7f'
const OTHER_CLIENT_MESSAGE_ID: string = '7d2e1f0a-3b4c-4d5e-8f60-1a2b3c4d5e6f'

describe('ChatTranscript unsettled prompts replaced by history (113.a.2.2 §5.6 rule 6)', () => {
  it('reports the sending prompt that a history user_message replaced, so its receipt can be asked', () => {
    const transcript: ChatTranscript = new ChatTranscript()
    transcript.addPendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, text: 'Mine' })

    const replacedIds: string[] = transcript.appendEvents([
      historyEvent({ sequence: 1, kind: 'user_message', turnId: null, text: 'Mine', channelMessageId: CLIENT_MESSAGE_ID })
    ])

    expect(replacedIds).toEqual([CLIENT_MESSAGE_ID])
  })

  it('reports an unknown prompt that a history user_message replaced', () => {
    const transcript: ChatTranscript = new ChatTranscript()
    transcript.addPendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, text: 'Mine' })
    transcript.updatePendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, state: 'unknown', message: null })

    const replacedIds: string[] = transcript.appendEvents([
      historyEvent({ sequence: 1, kind: 'user_message', turnId: null, text: 'Mine', channelMessageId: CLIENT_MESSAGE_ID })
    ])

    expect(replacedIds).toEqual([CLIENT_MESSAGE_ID])
  })

  it('reports nothing when the replaced prompt already had a settled state', () => {
    const transcript: ChatTranscript = new ChatTranscript()
    transcript.addPendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, text: 'Mine' })
    transcript.updatePendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, state: 'accepted', message: null })

    const replacedIds: string[] = transcript.appendEvents([
      historyEvent({ sequence: 1, kind: 'user_message', turnId: null, text: 'Mine', channelMessageId: CLIENT_MESSAGE_ID })
    ])

    expect(replacedIds).toEqual([])
  })

  it('reports nothing for a user_message that replaced no pending prompt', () => {
    const transcript: ChatTranscript = new ChatTranscript()

    const replacedIds: string[] = transcript.appendEvents([historyEvent({ sequence: 1, kind: 'user_message', turnId: null, text: 'Typed in the TUI' })])

    expect(replacedIds).toEqual([])
  })

  it('reports an unsettled prompt that a page restored from history, and then clears the report', () => {
    const transcript: ChatTranscript = new ChatTranscript()
    transcript.addPendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, text: 'Mine' })
    transcript.updatePendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, state: 'unknown', message: null })

    const replacedIds: string[] = transcript.applyPage(
      historyPage({
        events: [historyEvent({ sequence: 1, kind: 'user_message', turnId: null, text: 'Mine', channelMessageId: CLIENT_MESSAGE_ID })],
        lastSequence: 1
      })
    )
    const nextIds: string[] = transcript.appendEvents([historyEvent({ sequence: 2, kind: 'run_started' })])

    expect(replacedIds).toEqual([CLIENT_MESSAGE_ID])
    expect(nextIds).toEqual([])
  })
})

describe('ChatTranscript pending prompts (113.a.2.2 §5.6, A8)', () => {
  it('replaces the pending bubble with one user bubble that carries the final state when its user_message arrives', () => {
    const transcript: ChatTranscript = new ChatTranscript()
    transcript.addPendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, text: 'List the files here' })
    transcript.updatePendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, state: 'accepted', message: null })

    transcript.appendEvents([
      historyEvent({ sequence: 1, kind: 'user_message', turnId: null, text: 'List the files here', channelMessageId: CLIENT_MESSAGE_ID })
    ])

    expect(transcript.entries()).toEqual([
      expect.objectContaining({
        kind: 'user',
        text: 'List the files here',
        channelMessageId: CLIENT_MESSAGE_ID,
        delivery: { state: 'accepted', message: null }
      })
    ])
  })

  it('keeps the replaced bubble at the pending prompt position when a TUI message was added after it', () => {
    const transcript: ChatTranscript = new ChatTranscript()
    transcript.addPendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, text: 'Desktop prompt' })
    transcript.appendEvents([historyEvent({ sequence: 1, kind: 'user_message', turnId: null, text: 'Typed in the TUI' })])

    transcript.appendEvents([
      historyEvent({ sequence: 2, kind: 'user_message', turnId: null, text: 'Desktop prompt', channelMessageId: CLIENT_MESSAGE_ID })
    ])

    expect(transcript.entries()).toEqual([
      expect.objectContaining({ kind: 'user', text: 'Desktop prompt', channelMessageId: CLIENT_MESSAGE_ID }),
      expect.objectContaining({ kind: 'user', text: 'Typed in the TUI', channelMessageId: null })
    ])
  })

  it('keeps both the pending bubble and a user_message with another channel message id', () => {
    const transcript: ChatTranscript = new ChatTranscript()
    transcript.addPendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, text: 'Mine' })

    transcript.appendEvents([
      historyEvent({ sequence: 1, kind: 'user_message', turnId: null, text: 'Theirs', channelMessageId: OTHER_CLIENT_MESSAGE_ID })
    ])

    expect(transcript.entries()).toEqual([
      expect.objectContaining({ kind: 'pending-user', clientMessageId: CLIENT_MESSAGE_ID, text: 'Mine' }),
      expect.objectContaining({ kind: 'user', text: 'Theirs', channelMessageId: OTHER_CLIENT_MESSAGE_ID })
    ])
  })

  it('does not add a second bubble when history already shows the prompt', () => {
    const transcript: ChatTranscript = new ChatTranscript()
    transcript.appendEvents([
      historyEvent({ sequence: 1, kind: 'user_message', turnId: null, text: 'Mine', channelMessageId: CLIENT_MESSAGE_ID })
    ])

    transcript.addPendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, text: 'Mine' })

    expect(transcript.entries()).toEqual([expect.objectContaining({ kind: 'user', channelMessageId: CLIENT_MESSAGE_ID })])
  })

  it('starts a pending prompt as sending when no state is given', () => {
    const transcript: ChatTranscript = new ChatTranscript()

    transcript.addPendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, text: 'Mine' })

    expect(transcript.entries()).toEqual([
      expect.objectContaining({ kind: 'pending-user', text: 'Mine', delivery: { state: 'sending', message: null } })
    ])
  })

  it('updates the state and failure message of a pending prompt', () => {
    const transcript: ChatTranscript = new ChatTranscript()
    transcript.addPendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, text: 'Mine' })

    transcript.updatePendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, state: 'failed', message: 'session is stopped' })

    expect(transcript.entries()).toEqual([
      expect.objectContaining({ kind: 'pending-user', delivery: { state: 'failed', message: 'session is stopped' } })
    ])
  })

  it('updates the replaced user bubble when a later receipt state arrives after history caught up', () => {
    const transcript: ChatTranscript = new ChatTranscript()
    transcript.addPendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, text: 'Mine' })
    transcript.appendEvents([
      historyEvent({ sequence: 1, kind: 'user_message', turnId: null, text: 'Mine', channelMessageId: CLIENT_MESSAGE_ID })
    ])

    transcript.updatePendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, state: 'answered', message: null })

    expect(transcript.entries()).toEqual([
      expect.objectContaining({ kind: 'user', delivery: { state: 'answered', message: null } })
    ])
  })

  it('ignores an update for a client message id the transcript does not hold', () => {
    const transcript: ChatTranscript = new ChatTranscript()
    transcript.addPendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, text: 'Mine' })
    const entriesBeforeUpdate: readonly ChatEntry[] = transcript.entries()

    transcript.updatePendingPrompt({ clientMessageId: OTHER_CLIENT_MESSAGE_ID, state: 'failed', message: 'boom' })

    expect(transcript.entries()).toEqual(entriesBeforeUpdate)
  })

  it('lists only pending prompts whose state is unknown', () => {
    const transcript: ChatTranscript = new ChatTranscript()
    transcript.addPendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, text: 'Lost in transit' })
    transcript.updatePendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, state: 'unknown', message: null })
    transcript.addPendingPrompt({ clientMessageId: OTHER_CLIENT_MESSAGE_ID, text: 'Still sending' })

    expect(transcript.unknownPendingPromptIds()).toEqual([CLIENT_MESSAGE_ID])
  })

  it('still lists an unknown prompt after history has replaced its bubble, so a receipt can refresh it', () => {
    const transcript: ChatTranscript = new ChatTranscript()
    transcript.addPendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, text: 'Mine' })
    transcript.updatePendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, state: 'unknown', message: null })

    transcript.appendEvents([
      historyEvent({ sequence: 1, kind: 'user_message', turnId: null, text: 'Mine', channelMessageId: CLIENT_MESSAGE_ID })
    ])

    expect(transcript.unknownPendingPromptIds()).toEqual([CLIENT_MESSAGE_ID])
  })

  it('keeps a pending prompt across applyPage when its user_message is not in the page', () => {
    const transcript: ChatTranscript = new ChatTranscript()
    transcript.addPendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, text: 'Still waiting' })

    transcript.applyPage(
      historyPage({
        events: [historyEvent({ sequence: 1, kind: 'user_message', turnId: null, text: 'Older message' })],
        lastSequence: 1
      })
    )

    expect(transcript.entries()).toEqual([
      expect.objectContaining({ kind: 'user', text: 'Older message' }),
      expect.objectContaining({ kind: 'pending-user', clientMessageId: CLIENT_MESSAGE_ID, text: 'Still waiting' })
    ])
  })

  it('drops the pending bubble across applyPage when the page holds its user_message, keeping its state on that bubble', () => {
    const transcript: ChatTranscript = new ChatTranscript()
    transcript.addPendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, text: 'Mine' })
    transcript.updatePendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, state: 'answered', message: null })

    transcript.applyPage(
      historyPage({
        events: [historyEvent({ sequence: 1, kind: 'user_message', turnId: null, text: 'Mine', channelMessageId: CLIENT_MESSAGE_ID })],
        lastSequence: 1
      })
    )

    expect(transcript.entries()).toEqual([
      expect.objectContaining({ kind: 'user', text: 'Mine', channelMessageId: CLIENT_MESSAGE_ID, delivery: { state: 'answered', message: null } })
    ])
  })
})
